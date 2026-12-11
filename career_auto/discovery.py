"""Find companies that are hiring and extract careers pages / HR emails.

Uses structured public feeds (HN "Who is hiring", Remotive, Arbeitnow, your custom list)
plus polite crawling of each company's own website. Google search is intentionally NOT
scraped (CAPTCHAs / blocks).
"""
from __future__ import annotations

import html as htmllib
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .config import AppConfig
from .db import StateDB

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36 CareerAutomation/1.0")

AGGREGATOR_DOMAINS = {
    "linkedin.com", "github.com", "twitter.com", "x.com", "facebook.com", "youtube.com",
    "medium.com", "ycombinator.com", "remotive.com", "arbeitnow.com", "indeed.com",
    "glassdoor.com", "glassdoor.co.in", "wellfound.com", "angel.co", "docs.google.com",
    "forms.gle", "bit.ly", "t.co", "tinyurl.com", "google.com", "notion.site", "notion.so",
    "naukri.com", "ambitionbox.com", "justdial.com", "sulekha.com", "indiamart.com",
    "clutch.co", "goodfirms.co", "zaubacorp.com", "tofler.in", "tracxn.com", "crunchbase.com",
    "builtin.com", "foundit.in", "shine.com", "timesjobs.com", "instahyre.com",
    "wikipedia.org", "duckduckgo.com", "bing.com",
}
ATS_DOMAINS = {
    "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "breezy.hr",
    "smartrecruiters.com", "myworkdayjobs.com", "bamboohr.com", "recruitee.com",
    "teamtailor.com", "personio.de", "personio.com",
}
BAD_EXT = {"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "woff", "woff2", "ttf", "map", "pdf"}
BAD_DOMAINS = {"example.com", "test.com", "domain.com", "email.com", "yoursite.com", "company.com",
               "sentry.io", "sentry.wixpress.com", "wixpress.com", "cloudflare.com", "w3.org",
               "schema.org"}
BAD_LOCAL = {"noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster",
             "webmaster", "support", "help", "abuse", "privacy", "legal", "dmca", "security",
             "compliance", "billing", "invoices", "sales", "press", "media", "pr", "marketing",
             "unsubscribe", "feedback", "investor", "investors", "accommodations",
             "accommodation", "accessibility", "ada", "comms", "communications", "benefits",
             "payroll", "immigration", "alumni", "events", "partners", "partnerships", "sponsors"}
HIRING_LOCAL = {"careers", "career", "jobs", "job", "hiring", "hire", "talent", "recruiting",
                "recruitment", "recruiter", "recruiters", "hr", "hrteam", "hrbp", "people",
                "peopleops", "peoplepartner", "talentacquisition", "ta", "founder", "cofounder",
                "co-founder", "join", "joinus", "apply", "work"}
GENERIC_LOCAL = {"info", "contact", "hello", "hi", "team", "office", "general", "admin", "mail"}
CAREER_PATH_WORDS = ("career", "jobs", "join", "hiring", "work-with-us", "openings", "positions")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,15}")


@dataclass
class CompanyLead:
    company_name: str
    role_title: str
    source: str
    domain: str | None = None
    careers_url: str | None = None
    hr_email: str | None = None
    job_url: str | None = None
    raw_text: str = ""


# ---------------------------------------------------------------- utilities
def has_valid_mx(domain: str) -> bool:
    """Quick DNS MX check to avoid bouncing on dead/non-mail domains."""
    if not domain:
        return False
    nslookup = shutil.which("nslookup")
    if not nslookup:
        return True
    try:
        out = subprocess.run(
            [nslookup, "-type=mx", domain],
            capture_output=True, text=True, timeout=5
        )
        return "mail exchanger" in out.stdout.lower() or "mx" in out.stdout.lower()
    except Exception:
        return True


def _host(url: str) -> str | None:
    if not url:
        return None
    if "//" not in url:
        url = "http://" + url
    try:
        h = (urlparse(url).hostname or "").lower()
    except ValueError:
        return None
    if h.startswith("www."):
        h = h[4:]
    return h if "." in h else None


def _under(host: str, domains: set[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def normalize_domain(url_or_domain: str) -> str | None:
    h = _host(url_or_domain)
    if not h or _under(h, AGGREGATOR_DOMAINS) or _under(h, ATS_DOMAINS):
        return None
    return h


def is_ats_or_careers_url(url: str) -> bool:
    h = _host(url)
    if not h:
        return False
    if _under(h, ATS_DOMAINS):
        return True
    path = (urlparse(url if "//" in url else "http://" + url).path or "").lower()
    return any(w in path for w in CAREER_PATH_WORDS)


def extract_and_rank_emails(text: str, company_domain: str | None = None,
                            allow_generic: bool = False) -> list[str]:
    text = htmllib.unescape(text or "")
    text = re.sub(r"(?i)&#0*64;|&commat;", "@", text)
    text = re.sub(r"(?i)(?<=[\w.\-])\s*[\[\(]\s*at\s*[\]\)]\s*(?=[\w\-])", "@", text)
    text = re.sub(r"(?i)(?<=[\w\-])\s*[\[\(]\s*dot\s*[\]\)]\s*(?=[\w\-])", ".", text)
    cd = (company_domain or "").lower()
    scored: dict[str, int] = {}
    for m in EMAIL_RE.findall(text):
        email = m.strip(".-_+").lower()
        if "@" not in email:
            continue
        local, dom = email.rsplit("@", 1)
        tld = dom.rsplit(".", 1)[-1]
        if not local or tld in BAD_EXT or dom in BAD_DOMAINS or any(
                dom.endswith("." + b) for b in BAD_DOMAINS):
            continue
        if any(local == b or local.startswith(b + "-") or local.startswith(b + "_")
               or local.startswith(b + ".") for b in BAD_LOCAL):
            continue
        base = re.split(r"[.\-_+]", local)[0]
        if local in HIRING_LOCAL or base in HIRING_LOCAL:
            score = 100
        elif local in GENERIC_LOCAL:
            if not allow_generic:
                continue
            score = 5
        else:
            score = 30
        if cd and (dom == cd or dom.endswith("." + cd)):
            score += 40
        scored[email] = max(score, scored.get(email, 0))
    return [e for e, _ in sorted(scored.items(), key=lambda kv: -kv[1])]


_GENERIC_ROLE_WORDS = {"engineer", "developer", "specialist", "programmer", "architect", "dev", "swe"}


def _norm_role_text(s: str) -> str:
    return re.sub(r"[\-_/]+", " ", (s or "").lower())


def role_matches(text: str, roles: list[str]) -> bool:
    if not roles:
        return True
    t = _norm_role_text(text)
    for r in roles:
        rn = _norm_role_text(r).strip()
        if not rn:
            continue
        if rn in t or rn.replace(" ", "") in t.replace(" ", ""):
            return True
        specific = [w for w in rn.split() if w not in _GENERIC_ROLE_WORDS and len(w) >= 3]
        if specific and specific != ["software"] and all(w in t for w in specific):
            return True
    return False


# ---------------------------------------------------------------- sources
def fetch_hn_who_is_hiring(client: httpx.Client, roles: list[str], limit: int) -> list[CompanyLead]:
    r = client.get("https://hn.algolia.com/api/v1/search_by_date",
                   params={"tags": "story,author_whoishiring", "query": "Who is hiring",
                           "hitsPerPage": 5})
    r.raise_for_status()
    hit = next((h for h in r.json().get("hits", [])
                if "who is hiring" in (h.get("title") or "").lower()), None)
    if not hit:
        return []
    r = client.get(f"https://hn.algolia.com/api/v1/items/{hit['objectID']}", timeout=30)
    r.raise_for_status()
    leads: list[CompanyLead] = []
    for c in r.json().get("children", []):
        raw = c.get("text") or ""
        if not raw:
            continue
        soup = BeautifulSoup(raw, "lxml")
        plain = soup.get_text("\n")
        if not role_matches(plain, roles):
            continue
        header = re.split(r"<p>|\n", raw, maxsplit=1)[0]
        header = BeautifulSoup(header, "lxml").get_text(" ").strip()
        parts = [p.strip() for p in header.split("|")]
        name = re.sub(r"\s*\([^)]*\)", "", parts[0] if parts else "").strip()
        if not name or len(name) > 60:
            continue
        role = next((p for p in parts[1:] if role_matches(p, roles) and len(p) < 80), "") \
            or (roles[0] if roles else "")
        domain = careers = None
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if is_ats_or_careers_url(href) and not careers:
                careers = href
            d = normalize_domain(href)
            if d and not domain:
                domain = d
        emails = extract_and_rank_emails(raw, domain, allow_generic=True)
        if domain:
            emails = [
                e for e in emails
                if e.endswith("@" + domain) or e.endswith("." + domain)
                or e.split("@", 1)[0].split(".")[0].split("-")[0] in HIRING_LOCAL
            ]
        leads.append(CompanyLead(name, role, "hn_hiring", domain, careers,
                                 emails[0] if emails else None, None, plain[:500]))
        if len(leads) >= limit:
            break
    return leads


def _job_api_leads(items, source, roles, limit, name_k, title_k, url_k, desc_k) -> list[CompanyLead]:
    leads = []
    for j in items:
        title = j.get(title_k) or ""
        blob = title + " " + " ".join(j.get("tags") or [])
        if not role_matches(blob, roles):
            continue
        desc = j.get(desc_k) or ""
        emails = extract_and_rank_emails(desc, allow_generic=True)
        leads.append(CompanyLead(j.get(name_k) or "", title, source, None, None,
                                 emails[0] if emails else None, j.get(url_k),
                                 BeautifulSoup(desc, "lxml").get_text(" ")[:300]))
        if len(leads) >= limit:
            break
    return [l for l in leads if l.company_name]


def fetch_remotive_jobs(client: httpx.Client, roles: list[str], limit: int) -> list[CompanyLead]:
    seen, leads = set(), []
    for role in (roles[:2] or [""]):
        r = client.get("https://remotive.com/api/remote-jobs", params={"search": role, "limit": 30})
        r.raise_for_status()
        for l in _job_api_leads(r.json().get("jobs", []), "remotive", roles, limit,
                                "company_name", "title", "url", "description"):
            if l.company_name.lower() not in seen:
                seen.add(l.company_name.lower())
                leads.append(l)
    return leads[:limit]


def fetch_arbeitnow_jobs(client: httpx.Client, roles: list[str], limit: int) -> list[CompanyLead]:
    r = client.get("https://www.arbeitnow.com/api/job-board-api")
    r.raise_for_status()
    return _job_api_leads(r.json().get("data", []), "arbeitnow", roles, limit,
                          "company_name", "title", "url", "description")


INDIA_TECH_HUBS = [
    ("Pune", "Kharadi"), ("Pune", "Viman Nagar"), ("Pune", "Hinjewadi"),
    ("Pune", "Baner"), ("Pune", "Hadapsar"),
    ("Bangalore", "Whitefield"), ("Bangalore", "Koramangala"), ("Bangalore", "HSR Layout"),
    ("Bangalore", "Electronic City"), ("Bangalore", "Indiranagar"),
    ("Hyderabad", "HITEC City"), ("Hyderabad", "Gachibowli"), ("Hyderabad", "Madhapur"),
    ("Ahmedabad", "SG Highway"), ("Ahmedabad", "Prahlad Nagar"),
    ("Gurgaon", "Cyber City"), ("Gurgaon", "Udyog Vihar"), ("Gurgaon", "Sohna Road"),
]


def fetch_india_it_companies(client: httpx.Client, roles: list[str], limit: int) -> list[CompanyLead]:
    """Discover small/mid-size IT companies in Indian tech hubs via DuckDuckGo HTML."""
    import random
    from urllib.parse import parse_qs

    hubs = list(INDIA_TECH_HUBS)
    random.shuffle(hubs)
    leads: list[CompanyLead] = []
    seen_doms: set[str] = set()
    role_hint = roles[0] if roles else "Software Engineer"
    for city, area in hubs[:4]:
        if len(leads) >= limit:
            break
        q = f'"{area}" "{city}" ("software" OR "IT") company careers OR "hr@"'
        try:
            r = client.post("https://html.duckduckgo.com/html/", data={"q": q}, timeout=12)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "lxml")
            for a in soup.select("a.result__a"):
                href = a.get("href") or ""
                if "uddg=" in href:
                    qs = parse_qs(urlparse(href).query)
                    href = qs.get("uddg", [href])[0]
                dom = normalize_domain(href)
                if not dom or dom in seen_doms:
                    continue
                seen_doms.add(dom)
                title = a.get_text(" ").strip()
                name = re.split(r"\s*[\|\-\u2013:]\s*", title)[0].strip()[:60] or dom.split(".")[0].title()
                leads.append(CompanyLead(
                    name, role_hint, f"india_it:{city}-{area}", dom,
                    href if is_ats_or_careers_url(href) else None))
                if len(leads) >= limit:
                    break
            time.sleep(0.8)
        except Exception:
            continue
    return leads


def fetch_linkedin_hiring_posts(config: AppConfig, limit: int) -> list[CompanyLead]:
    """Search LinkedIn hiring posts using the saved browser session to find HR/recruiter emails."""
    from urllib.parse import quote
    from playwright.sync_api import sync_playwright
    from .linkedin import check_security_gate, _logged_in

    profile = config.path(config.linkedin.profile_dir)
    if not profile.exists():
        return []
    leads: list[CompanyLead] = []
    seen_emails: set[str] = set()
    role_q = config.search.roles[0] if config.search.roles else "Java Backend Developer"
    url = (f"https://www.linkedin.com/search/results/content/"
           f"?keywords={quote(f'hiring {role_q} India email')}&origin=GLOBAL_SEARCH_HEADER")
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(profile), headless=True, viewport={"width": 1366, "height": 860},
            args=["--disable-blink-features=AutomationControlled"])
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(3500)
            check_security_gate(page)
            if not _logged_in(page):
                return []
            for _ in range(3):
                page.evaluate("window.scrollBy(0, 1200)")
                page.wait_for_timeout(1500)
            texts = page.locator("div.feed-shared-update-v2, div[data-urn*='activity']").all_inner_texts()
            for t in texts:
                emails = extract_and_rank_emails(t, allow_generic=True)
                if not emails:
                    continue
                em = emails[0]
                if em in seen_emails:
                    continue
                seen_emails.add(em)
                dom = em.split("@", 1)[1]
                comp = dom.split(".")[0].title()
                leads.append(CompanyLead(comp, role_q, "linkedin_posts", dom, None, em, None, t[:400]))
                if len(leads) >= limit:
                    break
        finally:
            ctx.close()
    return leads


def load_custom_companies(file_path: Path) -> list[CompanyLead]:
    leads: list[CompanyLead] = []
    if not file_path.is_file():
        return leads
    for line in file_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 1:
            dom = normalize_domain(parts[0])
            if dom:
                leads.append(CompanyLead(dom.split(".")[0].title(), "", "custom", dom,
                                         parts[0] if is_ats_or_careers_url(parts[0]) else None))
        else:
            url = parts[1]
            leads.append(CompanyLead(parts[0], parts[2] if len(parts) > 2 else "", "custom",
                                     normalize_domain(url),
                                     url if is_ats_or_careers_url(url) else None))
    return leads


# ---------------------------------------------------------------- enrichment
def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def resolve_domain_from_name(client: httpx.Client, company_name: str) -> str | None:
    slug = _slug(company_name)
    if len(slug) < 2:
        return None
    try:
        r = client.get("https://autocomplete.clearbit.com/v1/companies/suggest",
                       params={"query": company_name}, timeout=5)
        if r.status_code == 200:
            for item in r.json():
                if _slug(item.get("name", "")).startswith(slug[:6]):
                    d = normalize_domain(item.get("domain", ""))
                    if d:
                        return d
    except Exception:
        pass
    # Fallback: guess slug.tld and verify the page actually mentions the company
    for tld in ("com", "io", "co", "ai", "dev"):
        try:
            r = client.get(f"https://{slug}.{tld}", timeout=5)
            if r.status_code == 200 and company_name.lower().split()[0] in r.text.lower():
                return f"{slug}.{tld}"
        except Exception:
            continue
    return None


def _get_html(client: httpx.Client, url: str, timeout: float = 7) -> str | None:
    try:
        r = client.get(url, timeout=timeout)
        if r.status_code == 200 and "html" in r.headers.get("content-type", "").lower():
            return r.text
    except Exception:
        pass
    return None


def crawl_company_for_contacts(client: httpx.Client, domain: str,
                               allow_generic: bool) -> tuple[str | None, str | None]:
    """Returns (best_email, careers_url)."""
    base = f"https://{domain}"
    home = _get_html(client, base)
    pages: list[str] = []
    careers_url = None
    if home:
        soup = BeautifulSoup(home, "lxml")
        words = ("career", "job", "hiring", "join", "work-with-us", "contact", "about", "team")
        cands = []
        for a in soup.find_all("a", href=True):
            href = urljoin(base + "/", a["href"])
            h = _host(href)
            if not h or not (h == domain or h.endswith("." + domain) or _under(h, ATS_DOMAINS)):
                continue
            low = href.lower()
            if any(w in low for w in words) and href not in cands:
                cands.append(href)
        ats = [c for c in cands if _under(_host(c) or "", ATS_DOMAINS)]
        carp = [c for c in cands if any(w in c.lower() for w in CAREER_PATH_WORDS)]
        careers_url = (ats or carp or [None])[0]
        pages = [c for c in cands if not _under(_host(c) or "", ATS_DOMAINS)]
        pages.sort(key=lambda u: 0 if any(w in u.lower() for w in CAREER_PATH_WORDS) else 1)
        pages = pages[:3]
    if not pages:
        pages = [f"{base}/careers", f"{base}/contact"]
    html_blobs = [home or ""]
    for p in pages:
        h = _get_html(client, p)
        if h:
            html_blobs.append(h)
            if not careers_url and any(w in p.lower() for w in CAREER_PATH_WORDS):
                careers_url = p
        time.sleep(0.3)
    emails = extract_and_rank_emails("\n".join(html_blobs), domain, allow_generic)
    return (emails[0] if emails else None), careers_url


def discover_hiring_companies(config: AppConfig, db: StateDB, target_email_count: int,
                              log_fn=print) -> tuple[list[CompanyLead], list[CompanyLead]]:
    """Returns (email_leads, careers_only_leads)."""
    s = config.search
    per_source = max(s.max_leads_to_scan, 20)
    leads: list[CompanyLead] = []
    with httpx.Client(headers={"User-Agent": UA}, follow_redirects=True, timeout=15) as client:
        sources = {
            "linkedin_posts": lambda: fetch_linkedin_hiring_posts(config, per_source),
            "india_it": lambda: fetch_india_it_companies(client, s.roles, per_source),
            "hn_hiring": lambda: fetch_hn_who_is_hiring(client, s.roles, per_source),
            "remotive": lambda: fetch_remotive_jobs(client, s.roles, per_source),
            "arbeitnow": lambda: fetch_arbeitnow_jobs(client, s.roles, per_source),
            "custom": lambda: load_custom_companies(config.path(s.custom_companies_file)),
        }
        for name in s.sources:
            fn = sources.get(name)
            if not fn:
                continue
            try:
                got = fn()
                log_fn(f"  source {name}: {len(got)} leads")
                leads.extend(got)
            except Exception as e:  # network hiccup must not stop other sources
                log_fn(f"  [warn] source {name} failed: {e}")

        # custom first (explicit user intent), then leads that already have emails
        leads.sort(key=lambda l: (l.source != "custom", not l.hr_email))
        seen: set[str] = set()
        email_leads: list[CompanyLead] = []
        careers_only: list[CompanyLead] = []
        scanned = 0
        for lead in leads:
            if len(email_leads) >= target_email_count or scanned >= s.max_leads_to_scan:
                break
            key = _slug(lead.company_name)
            if not key or key in seen:
                continue
            seen.add(key)
            if lead.hr_email and db.is_email_contacted(lead.hr_email):
                continue
            if lead.domain and db.is_domain_contacted(lead.domain):
                continue
            if not lead.hr_email:
                scanned += 1
                try:
                    if not lead.domain:
                        lead.domain = resolve_domain_from_name(client, lead.company_name)
                    if lead.domain:
                        if db.is_domain_contacted(lead.domain):
                            continue
                        email, careers = crawl_company_for_contacts(
                            client, lead.domain, s.allow_generic_inbox)
                        lead.hr_email = email
                        lead.careers_url = lead.careers_url or careers
                except Exception as e:
                    log_fn(f"  [warn] crawl failed for {lead.company_name}: {e}")
                    continue
            if lead.hr_email and not db.is_email_contacted(lead.hr_email):
                em_dom = lead.hr_email.split("@", 1)[1]
                if not has_valid_mx(em_dom):
                    log_fn(f"  [skip] {lead.company_name}: {lead.hr_email} (no valid MX record)")
                    continue
                email_leads.append(lead)
                log_fn(f"  + {lead.company_name}: {lead.hr_email}")
            elif lead.careers_url:
                careers_only.append(lead)
                log_fn(f"  ~ {lead.company_name}: careers page only ({lead.careers_url})")
    return email_leads, careers_only
