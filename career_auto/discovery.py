"""Find companies that are hiring and extract careers pages / HR emails.

Uses structured public feeds (HN "Who is hiring", Remotive, Arbeitnow, your custom list)
plus polite crawling of each company's own website. Google search is intentionally NOT
scraped (CAPTCHAs / blocks).
"""
from __future__ import annotations

import html as htmllib
import json
import random
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .config import AppConfig
from .db import StateDB

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")

AGGREGATOR_DOMAINS = {
    "linkedin.com", "github.com", "twitter.com", "x.com", "facebook.com", "youtube.com",
    "medium.com", "ycombinator.com", "remotive.com", "arbeitnow.com", "indeed.com",
    "glassdoor.com", "glassdoor.co.in", "wellfound.com", "angel.co", "docs.google.com",
    "forms.gle", "bit.ly", "t.co", "tinyurl.com", "google.com", "notion.site", "notion.so",
    "naukri.com", "ambitionbox.com", "justdial.com", "sulekha.com", "indiamart.com",
    "clutch.co", "goodfirms.co", "zaubacorp.com", "tofler.in", "tracxn.com", "crunchbase.com",
    "builtin.com", "foundit.in", "shine.com", "timesjobs.com", "instahyre.com",
    "wikipedia.org", "duckduckgo.com", "bing.com",
    "mercurynews.com", "bayareanewsgroup.com", "nytimes.com", "techcrunch.com", "forbes.com",
    "bloomberg.com", "reuters.com", "yourstory.com", "inc42.com", "indiatimes.com",
    "economictimes.com", "livemint.com", "moneycontrol.com", "business-standard.com",
    "prnewswire.com", "businesswire.com",
}
ATS_DOMAINS = {
    "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "breezy.hr",
    "smartrecruiters.com", "myworkdayjobs.com", "bamboohr.com", "recruitee.com",
    "teamtailor.com", "personio.de", "personio.com",
}
BAD_EXT = {"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "woff", "woff2", "ttf", "map", "pdf"}
PLACEHOLDER_DOMAINS = {"example.com", "test.com", "domain.com", "email.com", "yoursite.com", "company.com",
                       "sentry.io", "sentry.wixpress.com", "wixpress.com", "cloudflare.com", "w3.org",
                       "schema.org", "acme.org", "acme.io", "contoso.com", "placeholder.com",
                       "yourdomain.com", "yourcompany.com"}
WEBMAIL_DOMAINS = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "rediffmail.com",
                   "proton.me", "protonmail.com", "live.com", "aol.com", "mailinator.com"}
# auto-discovery rejects placeholders AND consumer webmail; explicit pastes only reject placeholders
BAD_DOMAINS = PLACEHOLDER_DOMAINS | WEBMAIL_DOMAINS
BAD_LOCAL = {"noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster",
             "webmaster", "support", "help", "abuse", "privacy", "legal", "dmca", "security",
             "compliance", "billing", "invoices", "sales", "press", "media", "pr", "marketing",
             "unsubscribe", "feedback", "investor", "investors", "accommodations",
             "accommodation", "accessibility", "ada", "comms", "communications", "benefits",
             "payroll", "immigration", "alumni", "events", "partners", "partnerships", "sponsors",
             "customer", "customers", "rfq", "quote", "quotes", "order", "orders", "editor", "editors",
             "editorial", "news", "newsroom", "advertising", "ads", "vendor", "vendors", "procurement",
             "supplier", "bug", "bounty", "newsletter", "webinar", "demo", "enquiry", "enquiries",
             "inquiry", "inquiries"}
HIRING_LOCAL = {"careers", "career", "jobs", "job", "hiring", "hire", "talent", "recruiting",
                "recruitment", "recruiter", "recruiters", "hr", "hrteam", "hrbp", "people",
                "peopleops", "peoplepartner", "talentacquisition", "ta", "founder", "cofounder",
                "co-founder", "join", "joinus", "apply", "work", "hrd", "hrindia", "indiahr",
                "indiacareers", "careersindia", "hiringindia", "resumes", "resume", "cv", "openings",
                "vacancies", "workwithus", "lateral", "tag"}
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
    db_id: int | None = None


# ---------------------------------------------------------------- utilities
_MX_CACHE: dict[str, bool] = {}


def has_valid_mx(domain: str) -> bool:
    """Quick DNS MX check to avoid bouncing on dead/non-mail domains (cached)."""
    if not domain:
        return False
    domain = domain.lower()
    if domain in _MX_CACHE:
        return _MX_CACHE[domain]
    nslookup = shutil.which("nslookup")
    if not nslookup:
        return True
    try:
        out = subprocess.run(
            [nslookup, "-type=mx", domain],
            capture_output=True, text=True, timeout=6
        )
        text = (out.stdout + out.stderr).lower()
        if "no servers could be reached" in text or "timed out" in text:
            return True  # DNS unreachable: unknown, do not cache or reject
        ok = "mail exchanger" in text
    except Exception:
        return True
    _MX_CACHE[domain] = ok
    return ok


def verify_leads_mx(leads: list, log_fn=print) -> list:
    """Parallel MX check; returns only leads whose email domain can receive mail."""
    if not leads:
        return []
    doms = sorted({l.hr_email.split("@", 1)[1].lower() for l in leads if l.hr_email})
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = dict(zip(doms, ex.map(has_valid_mx, doms)))
    good = []
    for l in leads:
        if res.get(l.hr_email.split("@", 1)[1].lower(), False):
            good.append(l)
        else:
            log_fn(f"  [skip] {l.company_name}: {l.hr_email} (no valid MX record)")
    return good


def is_excluded_domain(domain_or_email: str, excluded: list | None) -> bool:
    """True if the domain (or the email's domain) equals / is a subdomain of an excluded domain."""
    d = (domain_or_email or "").lower().strip()
    if "@" in d:
        d = d.rsplit("@", 1)[1]
    if not d:
        return False
    return any(d == x.lower() or d.endswith("." + x.lower()) for x in (excluded or []) if x)


def _is_bad_local(local: str) -> bool:
    return any(local == b or local.startswith((b + "-", b + "_", b + ".")) for b in BAD_LOCAL)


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
        if _is_bad_local(local):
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


# ---------------------------------------------------------------- pasted / ChatGPT leads
_ROLE_WORDS = re.compile(r"(?i)\b(engineer|developer|programmer|architect|sde|analyst|tester|qa|devops|"
                         r"lead|intern|specialist|manager|full[- ]?stack|backend|frontend)\b")
_LABEL_RE = re.compile(r"(?i)\b(?:hr\s+|hiring\s+|careers?\s+|recruiter\s+|contact\s+|official\s+)?"
                       r"(?:e-?mail(?:\s+(?:id|address))?|mail\s*id)\s*[:\-]?")
_NOT_NAMES = {"email", "e-mail", "contact", "hr", "mail", "id", "role", "company", "name", "location",
              "city", "website", "hr email", "email id", "email address", "hiring", "careers"}


def _brand_from_domain(domain: str | None) -> str:
    if not domain or domain in WEBMAIL_DOMAINS:
        return "Hiring"
    return domain.split(".")[0].replace("-", " ").title()


def _clean_company(s: str) -> str:
    s = re.sub(r"^\s*(?:\d+[.)]|[-*\u2022#>]+)\s*", "", s or "")
    s = re.sub(r"[*_`#]", "", s)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" \t:-\u2013\u2014|,;()[]")


def _pasted_email_ok(email: str, excluded: list | None) -> bool:
    email = email.lower()
    if "@" not in email:
        return False
    local, dom = email.rsplit("@", 1)
    tld = dom.rsplit(".", 1)[-1]
    if not local or tld in BAD_EXT or dom in PLACEHOLDER_DOMAINS or any(
            dom.endswith("." + b) for b in PLACEHOLDER_DOMAINS):
        return False
    if _is_bad_local(local) or is_excluded_domain(dom, excluded):
        return False
    return True


def parse_pasted_leads(raw_text: str, default_role: str = "Java Backend Developer",
                       excluded_domains: list | None = None, source: str = "pasted") -> list:
    """Parse a ChatGPT answer (markdown table / numbered list / CSV / bare emails) into leads."""
    text = htmllib.unescape(raw_text or "")
    text = re.sub(r"\[([^\]]*)\]\(mailto:[^)]*\)", r"\1", text)
    text = re.sub(r"(?i)(?<=[\w.\-])\s*[\[\(]\s*at\s*[\]\)]\s*(?=[\w\-])", "@", text)
    text = re.sub(r"(?i)(?<=[\w\-])\s*[\[\(]\s*dot\s*[\]\)]\s*(?=[\w\-])", ".", text)
    leads: list[CompanyLead] = []
    seen: set[str] = set()
    last_heading = ""

    def add(email: str, company: str, role: str) -> None:
        email = email.strip(".-_+<>()[]").lower()
        if email in seen or not _pasted_email_ok(email, excluded_domains):
            return
        seen.add(email)
        dom = email.rsplit("@", 1)[1]
        domain = None if dom in WEBMAIL_DOMAINS else dom
        company = _clean_company(company)
        if (len(company) < 2 or len(company) > 60 or "@" in company
                or company.lower() in _NOT_NAMES or company.isdigit()):
            company = _brand_from_domain(domain)
        leads.append(CompanyLead(company, role or default_role, source, domain, None, email))

    for line in text.splitlines():
        if not line.strip() or re.fullmatch(r"[\s|:\-]+", line):
            continue
        emails = EMAIL_RE.findall(line)
        if not emails:
            plain = _clean_company(line)
            if (2 <= len(plain) <= 60 and len(plain.split()) <= 6 and line.count("|") <= 1
                    and "," not in plain):
                last_heading = plain
            continue
        cells = None
        if line.count("|") >= 2:
            cells = [c.strip(" *`") for c in line.strip().strip("|").split("|")]
        elif "," in line or "\t" in line:
            parts = [c.strip(" *`\"'") for c in re.split(r"[,\t]", line)]
            if any(EMAIL_RE.fullmatch(c.strip("<>()[] ")) for c in parts):
                cells = parts
        if cells:
            email_cells = [c for c in cells if EMAIL_RE.search(c)]
            others = [c for c in cells if c and not EMAIL_RE.search(c) and not c.isdigit()
                      and not c.lower().startswith("http") and re.search(r"[A-Za-z]", c)]
            role = next((c for c in others if _ROLE_WORDS.search(c) and len(c) < 80), "")
            company = next((c for c in others if c != role), "") or last_heading
            for cell in email_cells:
                for em in EMAIL_RE.findall(cell):
                    add(em, company, role)
            continue
        bold = re.search(r"\*\*(.+?)\*\*", line)
        role = ""
        paren = re.findall(r"\(([^()]{3,70})\)", EMAIL_RE.sub(" ", line))
        role = next((p for p in paren if _ROLE_WORDS.search(p)), "")
        if bold and not EMAIL_RE.search(bold.group(1)):
            cand = bold.group(1)
        else:
            stripped = _LABEL_RE.sub(" ", EMAIL_RE.sub(" ", line))
            pieces = [p for p in re.split(r"\s[-\u2013\u2014]\s|:|\(|,|\|", stripped) if _clean_company(p)]
            cand = pieces[0] if pieces else ""
        cand = _clean_company(cand)
        if len(cand) < 2 or cand.lower() in _NOT_NAMES:
            cand, last_heading = last_heading, ""
        for em in emails:
            add(em, cand, role)
    return leads


def import_leads_text(config: AppConfig, db: StateDB, raw_text: str, source: str = "pasted",
                      log_fn=print) -> dict:
    """Parse pasted text, MX-verify, and add new leads to the persistent send queue."""
    default_role = config.search.roles[0] if config.search.roles else "Software Engineer"
    parsed = parse_pasted_leads(raw_text, default_role, config.search.excluded_domains, source)
    log_fn(f"Parsed {len(parsed)} email(s) from the pasted text.")
    verified = verify_leads_mx(parsed, log_fn)
    added = skipped = 0
    for l in verified:
        if db.enqueue_company_lead(l.company_name, l.hr_email, l.domain, l.role_title, source,
                                   None, dedup_domain=False):
            added += 1
            log_fn(f"  + queued {l.company_name} <{l.hr_email}>")
        else:
            skipped += 1
    skipped += len(parsed) - len(verified)
    queued = db.count_queued_emails()
    log_fn(f"Added {added}, skipped {skipped} (duplicates / invalid). Queue now holds {queued} email(s).")
    return {"parsed": len(parsed), "added": added, "skipped": skipped, "queued_total": queued}


# ---------------------------------------------------------------- sources
def fetch_hn_who_is_hiring(client: httpx.Client, roles: list[str], limit: int) -> list[CompanyLead]:
    r = client.get("https://hn.algolia.com/api/v1/search_by_date",
                   params={"tags": "story,author_whoishiring", "query": "Who is hiring",
                           "hitsPerPage": 8})
    r.raise_for_status()
    hits = [h for h in r.json().get("hits", [])
            if "who is hiring" in (h.get("title") or "").lower()][:3]
    leads: list[CompanyLead] = []
    for hit in hits:
        r = client.get(f"https://hn.algolia.com/api/v1/items/{hit['objectID']}", timeout=30)
        r.raise_for_status()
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
                return leads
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
    for role in (roles or [""]):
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


def fetch_jobicy_jobs(client: httpx.Client, roles: list[str], limit: int) -> list[CompanyLead]:
    known = ("java", "python", "backend", "automation", "developer", "engineer")
    tags = []
    for role in roles:
        for w in re.findall(r"[a-z]+", role.lower()):
            if w in known[:4] and w not in tags:
                tags.append(w)
    tags = tags or ["java", "python"]
    seen, leads = set(), []
    for tag in tags[:4]:
        r = client.get("https://jobicy.com/api/v2/remote-jobs", params={"count": 50, "tag": tag})
        if r.status_code != 200:
            continue
        for l in _job_api_leads(r.json().get("jobs", []), "jobicy", roles, limit,
                                "companyName", "jobTitle", "url", "jobDescription"):
            if l.company_name.lower() not in seen:
                seen.add(l.company_name.lower())
                leads.append(l)
    return leads[:limit]


INDIA_TECH_HUBS = [
    ("Pune", "Kharadi"), ("Pune", "Viman Nagar"), ("Pune", "Hinjewadi"),
    ("Pune", "Baner"), ("Pune", "Hadapsar"),
    ("Bangalore", "Whitefield"), ("Bangalore", "Koramangala"), ("Bangalore", "HSR Layout"),
    ("Bangalore", "Electronic City"), ("Bangalore", "Indiranagar"),
    ("Hyderabad", "HITEC City"), ("Hyderabad", "Gachibowli"), ("Hyderabad", "Madhapur"),
    ("Ahmedabad", "SG Highway"), ("Ahmedabad", "Prahlad Nagar"),
    ("Gurgaon", "Cyber City"), ("Gurgaon", "Udyog Vihar"), ("Gurgaon", "Sohna Road"),
]

# Verified well-known product-based and IT service-based companies (500-1000+ employees).
# Maps domain -> (Official Company Name, "product" | "service", approx_employee_count)
VERIFIED_COMPANIES: dict[str, tuple[str, str, int]] = {
    # Pune
    "persistent.com": ("Persistent Systems", "service", 23000),
    "cybage.com": ("Cybage Software", "service", 7000),
    "zensar.com": ("Zensar Technologies", "service", 10000),
    "kpit.com": ("KPIT Technologies", "service", 12000),
    "harbingergroup.com": ("Harbinger Group", "service", 800),
    "synechron.com": ("Synechron", "service", 14000),
    "infobeans.com": ("InfoBeans", "service", 1500),
    "neosofttech.com": ("NeoSOFT", "service", 4000),
    "nitorinfotech.com": ("Nitor Infotech", "service", 600),
    "icertis.com": ("Icertis", "product", 2000),
    "druva.com": ("Druva", "product", 1000),
    "pubmatic.com": ("PubMatic", "product", 1000),
    "bitwiseglobal.com": ("Bitwise", "service", 1200),
    "quickheal.com": ("Quick Heal Technologies", "product", 1000),
    "eclerx.com": ("eClerx", "service", 16000),
    "tavisca.com": ("Tavisca", "product", 600),
    "birlasoft.com": ("Birlasoft", "service", 12000),
    "yash.com": ("YASH Technologies", "service", 8000),
    # Bangalore
    "razorpay.com": ("Razorpay", "product", 3000),
    "postman.com": ("Postman", "product", 1200),
    "freshworks.com": ("Freshworks", "product", 5000),
    "zeta.tech": ("Zeta", "product", 1700),
    "chargebee.com": ("Chargebee", "product", 1000),
    "browserstack.com": ("BrowserStack", "product", 1200),
    "innovaccer.com": ("Innovaccer", "product", 1500),
    "mindtickle.com": ("MindTickle", "product", 800),
    "cleartax.in": ("Clear (ClearTax)", "product", 1000),
    "groww.in": ("Groww", "product", 1500),
    "meesho.com": ("Meesho", "product", 2000),
    "sharechat.com": ("ShareChat", "product", 1000),
    "whatfix.com": ("Whatfix", "product", 900),
    "uniphore.com": ("Uniphore", "product", 1000),
    "yellow.ai": ("Yellow.ai", "product", 700),
    "gupshup.io": ("Gupshup", "product", 1000),
    "capillarytech.com": ("Capillary Technologies", "product", 800),
    "clevertap.com": ("CleverTap", "product", 700),
    "moengage.com": ("MoEngage", "product", 800),
    "sigmoid.com": ("Sigmoid", "service", 800),
    "tekion.com": ("Tekion", "product", 3000),
    "nutanix.com": ("Nutanix", "product", 7000),
    "thoughtspot.com": ("ThoughtSpot", "product", 1000),
    "sumologic.com": ("Sumo Logic", "product", 900),
    "zoho.com": ("Zoho", "product", 15000),
    "happiestminds.com": ("Happiest Minds", "service", 5000),
    "brillio.com": ("Brillio", "service", 6000),
    "quantiphi.com": ("Quantiphi", "service", 4000),
    "hashedin.com": ("HashedIn by Deloitte", "service", 2500),
    "altimetrik.com": ("Altimetrik", "service", 6000),
    "ti.com": ("Texas Instruments", "product", 30000),
    "photon.com": ("Photon", "service", 6000),
    # Hyderabad
    "darwinbox.com": ("Darwinbox", "product", 1000),
    "zenoti.com": ("Zenoti", "product", 900),
    "vymo.com": ("Vymo", "product", 500),
    "cyient.com": ("Cyient", "service", 15000),
    "sonata-software.com": ("Sonata Software", "service", 6500),
    "coforge.com": ("Coforge", "service", 24000),
    "softserveinc.com": ("SoftServe", "service", 12000),
    "thoughtworks.com": ("ThoughtWorks", "service", 11000),
    "innominds.com": ("Innominds", "service", 1500),
    "virtusa.com": ("Virtusa", "service", 30000),
    "ramco.com": ("Ramco Systems", "product", 1500),
    "hexaware.com": ("Hexaware Technologies", "service", 28000),
    "epam.com": ("EPAM Systems", "service", 50000),
    "globallogic.com": ("GlobalLogic", "service", 30000),
    "mastek.com": ("Mastek", "service", 5500),
    # Ahmedabad
    "einfochips.com": ("eInfochips", "service", 2500),
    "tatvasoft.com": ("TatvaSoft", "service", 1000),
    "simform.com": ("Simform", "service", 1000),
    "crestdatasys.com": ("Crest Data Systems", "service", 1000),
    "bacancytechnology.com": ("Bacancy Technology", "service", 1000),
    "brainvire.com": ("Brainvire", "service", 1500),
    "azilen.com": ("Azilen Technologies", "service", 500),
    "radixweb.com": ("Radixweb", "service", 650),
    # Gurgaon / NCR
    "policybazaar.com": ("Policybazaar", "product", 5000),
    "sprinklr.com": ("Sprinklr", "product", 4000),
    "nagarro.com": ("Nagarro", "service", 18000),
    "evalueserve.com": ("Evalueserve", "service", 5000),
    "exlservice.com": ("EXL Service", "service", 50000),
    "zs.com": ("ZS Associates", "service", 13000),
    "mobikwik.com": ("MobiKwik", "product", 600),
    "delhivery.com": ("Delhivery", "product", 5000),
    "cars24.com": ("CARS24", "product", 5000),
    "urbancompany.com": ("Urban Company", "product", 1500),
    "appinventiv.com": ("Appinventiv", "service", 1500),
    "spinny.com": ("Spinny", "product", 3000),
    "newgen.com": ("Newgen Software", "product", 4000),
    "wingify.com": ("Wingify", "product", 500),
    "paytm.com": ("Paytm", "product", 10000),
    "ofbusiness.com": ("OfBusiness", "product", 1500),
}

# Staffing/recruiting agencies & bodyshops to reject automatically
_STAFFING_DOMAIN_PATTERNS = (
    "staffing", "recruiting", "recruitment", "placement", "manpower", "headhunt",
    "hrsolutions", "talentsearch", "kloudhire", "vdart", "dexian", "randstad",
    "adecco", "teamlease", "quess", "kellyservices", "hirepro", "consultancy",
)

# Curated mid-size & established software / product / SaaS / fintech / IT-services companies (500+ employees).
INDIA_IT_COMPANIES = list(VERIFIED_COMPANIES.keys())


def fetch_india_it_companies(client: httpx.Client, roles: list[str], limit: int,
                             known_domains: set | None = None) -> list[CompanyLead]:
    """Small/mid IT companies in Indian tech hubs: polite web search + a curated pool."""
    from urllib.parse import parse_qs

    known = {d.lower() for d in (known_domains or set())}
    hubs = list(INDIA_TECH_HUBS)
    random.shuffle(hubs)
    leads: list[CompanyLead] = []
    seen_doms: set[str] = set(known)
    role_hint = roles[0] if roles else "Software Engineer"
    web_cap = max(5, limit // 3)
    for city, area in hubs[:3]:
        if len(leads) >= web_cap:
            break
        q = f'"{area}" "{city}" ("software" OR "IT") company careers OR "hr@"'
        try:
            r = client.post("https://html.duckduckgo.com/html/", data={"q": q}, timeout=12)
            if r.status_code != 200:
                continue  # blocked / challenged: simply skip, never bypass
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
                if len(leads) >= web_cap:
                    break
            time.sleep(0.8)
        except Exception:
            continue
    pool = [d for d in INDIA_IT_COMPANIES if d not in seen_doms]
    random.shuffle(pool)
    for dom in pool:
        if len(leads) >= limit:
            break
        official = VERIFIED_COMPANIES[dom][0] if dom in VERIFIED_COMPANIES else _brand_from_domain(dom)
        leads.append(CompanyLead(official, role_hint, "india_it:curated", dom))
    return leads


LINKEDIN_POST_QUERIES = [
    ("hiring Java Spring Boot India email", "Java Backend Developer"),
    ("hiring Java Backend Developer Pune Bangalore Hyderabad resume", "Java Backend Developer"),
    ("hiring Microservices Java Developer India careers@", "Java Backend Developer"),
    ("hiring Python Playwright Automation India email", "Automation Specialist"),
    ("hiring Automation Engineer Selenium Python India resume", "Automation Specialist"),
    ("hiring QA Automation SDET Python India share your resume", "Automation Specialist"),
    ("hiring AI Engineer LLM RAG India email", "AI Engineer"),
    ("hiring Machine Learning NLP Engineer India share your resume", "AI Engineer"),
    ("hiring Generative AI Agentic AI Engineer India resume", "AI Engineer"),
    ("hiring Software Engineer Backend AI India careers@", "Java Backend, Automation & AI Engineering"),
]


def _build_linkedin_post_queries(config: AppConfig) -> list[tuple[str, str]]:
    """Generate clean (query, target_role) pairs mapped strictly to real roles (never cert/tool titles)."""
    pairs: list[tuple[str, str]] = list(LINKEDIN_POST_QUERIES)
    seen_q = {q.lower() for q, _ in pairs}
    for role in (config.search.roles or []):
        r = role.strip()
        if not r:
            continue
        for tmpl in ("hiring {role} India email", "hiring {role} Pune Bangalore Hyderabad share your resume"):
            q = tmpl.format(role=r)
            if q.lower() not in seen_q:
                seen_q.add(q.lower())
                pairs.append((q, r))
    return pairs
_EXPAND_MORE_JS = r"""
() => { let n = 0;
  for (const b of document.querySelectorAll('main button')) {
    const t = (b.innerText || '').trim().toLowerCase();
    if (/^(\u2026|\.\.\.)?\s*(see )?more$/.test(t)) { try { b.click(); n++; } catch (e) {} }
  }
  return n; }
"""


def fetch_linkedin_hiring_posts(config: AppConfig, limit: int) -> list[CompanyLead]:
    """Search LinkedIn hiring posts (saved browser session) for recruiter emails."""
    from playwright.sync_api import sync_playwright
    from .linkedin import _launch, _logged_in, check_security_gate

    profile = config.path(config.linkedin.profile_dir)
    if not profile.exists():
        return []
    leads: list[CompanyLead] = []
    seen_emails: set[str] = set()
    queries = _build_linkedin_post_queries(config)
    random.shuffle(queries)
    with sync_playwright() as pw:
        ctx = _launch(config, pw, headless=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            for q, role_label in queries[:8]:
                url = ("https://www.linkedin.com/search/results/content/"
                       f"?keywords={quote(q)}&origin=GLOBAL_SEARCH_HEADER&sortBy=%22date_posted%22")
                page.goto(url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(3000)
                check_security_gate(page)
                if not _logged_in(page):
                    return leads
                for _ in range(5):
                    page.evaluate("window.scrollBy(0, 1200)")
                    page.wait_for_timeout(1200)
                try:
                    page.evaluate(_EXPAND_MORE_JS)
                    page.wait_for_timeout(600)
                except Exception:
                    pass
                texts = page.locator("div.feed-shared-update-v2, div[data-urn*='activity'], "
                                     "div[role='listitem'], li.reusable-search__result-container"
                                     ).all_inner_texts()
                if not texts:
                    try:
                        texts = [page.locator("main").first.inner_text(timeout=3000)]
                    except Exception:
                        texts = []
                for t in texts:
                    for em in extract_and_rank_emails(t, allow_generic=False):
                        if em in seen_emails:
                            continue
                        seen_emails.add(em)
                        dom = em.split("@", 1)[1]
                        leads.append(CompanyLead(_brand_from_domain(dom), role_label,
                                                 "linkedin_posts", dom, None, em, None, t[:400]))
                if len(leads) >= limit:
                    break
        finally:
            ctx.close()
    return leads[:limit]


# ---------------------------------------------------------------- AI web search
def _ai_prompt(config: AppConfig, n: int, focus: str, exclude: list[str]) -> str:
    roles = ", ".join(config.search.roles) or "Java Backend Developer, Automation Specialist, AI Engineer"
    locs = ", ".join(config.search.locations) or "India"
    min_emp = getattr(config.search, "min_employees", 500)
    ex = ", ".join(exclude[:150]) or "none"
    return (
        f"Use web search to find {n} well-known, established, reputable product-based or IT service-based companies "
        f"with {min_emp}-1000+ employees (mid-size to large recognized tech companies) that are hiring for: {roles}.\n"
        f"Focus: {focus}. Candidate skills: {config.profile.skills}. Preferred locations: {locs}.\n"
        "STRICT COMPANY QUALITY RULES:\n"
        f"- ONLY include well-known, reliable product-based or IT service-based companies with at least {min_emp} employees.\n"
        "- STRICTLY EXCLUDE tiny unknown startups (<500 employees), obscure local shops, and staffing/recruiting/placement agencies.\n"
        "- For each company return the PUBLICLY PUBLISHED HR / recruiting / careers email address "
        "(for example hr@, careers@, jobs@, talent@, recruitment@) found on their official website, careers page, or "
        "official job posts. Do NOT guess or invent addresses; skip a company if no real email is published.\n"
        f"- Do not include these domains: {ex}.\n"
        "Reply with ONLY a JSON array (no prose, no markdown) of objects with keys: "
        '"company", "domain", "email", "role" (use one of: "Java Backend Developer", "Automation Specialist", "AI Engineer").')


def _extract_json_array(text: str) -> list:
    text = text or ""
    m = re.search(r"\[.*\]", text, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            if isinstance(data, list):
                return [d for d in data if isinstance(d, dict)]
        except ValueError:
            pass
    return []


_GEMINI_MODELS_CACHE: list[str] = []


def _gemini_models(client: httpx.Client, api_key: str) -> list[str]:
    if _GEMINI_MODELS_CACHE:
        return _GEMINI_MODELS_CACHE
    try:
        r = client.get("https://generativelanguage.googleapis.com/v1beta/models",
                       headers={"x-goog-api-key": api_key}, timeout=15)
        if r.status_code == 200:
            names = [
                m["name"].split("/", 1)[-1]
                for m in r.json().get("models", [])
                if "generateContent" in (m.get("supportedGenerationMethods") or [])
                and "flash" in m.get("name", "").lower()
                and not any(x in m.get("name", "").lower() for x in ("lite", "omni", "preview"))
            ]
            if names:
                names.sort(reverse=True)
                _GEMINI_MODELS_CACHE.extend(names[:4])
                return _GEMINI_MODELS_CACHE
    except Exception:
        pass
    return ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]


def _ai_call(client: httpx.Client, config: AppConfig, prompt: str, log_fn=print) -> str:
    """Run the prompt on the first configured provider that answers; returns raw text."""
    if config.gemini_api_key:
        for model in _gemini_models(client, config.gemini_api_key):
            try:
                # NOTE: no responseMimeType here - it is rejected together with the google_search tool.
                r = client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": config.gemini_api_key},
                    json={"contents": [{"parts": [{"text": prompt}]}],
                          "tools": [{"google_search": {}}]}, timeout=60)
                if r.status_code != 200:
                    log_fn(f"  [ai] Gemini {model}: HTTP {r.status_code}")
                    continue
                parts = (r.json().get("candidates") or [{}])[0].get("content", {}).get("parts", [])
                text = "\n".join(p.get("text", "") for p in parts)
                if text.strip():
                    return text
            except Exception as e:
                log_fn(f"  [ai] Gemini {model} failed: {str(e)[:100]}")
    if config.openai_api_key:
        for model in ("gpt-4o-mini", "gpt-4o"):
            try:
                r = client.post("https://api.openai.com/v1/responses",
                                headers={"Authorization": f"Bearer {config.openai_api_key}"},
                                json={"model": model, "tools": [{"type": "web_search_preview"}],
                                      "input": prompt}, timeout=60)
                if r.status_code != 200:
                    log_fn(f"  [ai] OpenAI {model}: HTTP {r.status_code}")
                    continue
                data = r.json()
                if data.get("output_text"):
                    return data["output_text"]
                chunks = [c.get("text", "") for o in data.get("output", [])
                          for c in (o.get("content") or []) if isinstance(c, dict)]
                if any(chunks):
                    return "\n".join(chunks)
            except Exception as e:
                log_fn(f"  [ai] OpenAI {model} failed: {str(e)[:100]}")
    if config.perplexity_api_key:
        try:
            r = client.post("https://api.perplexity.ai/chat/completions",
                            headers={"Authorization": f"Bearer {config.perplexity_api_key}"},
                            json={"model": "sonar", "messages": [{"role": "user", "content": prompt}]},
                            timeout=60)
            if r.status_code == 200:
                return r.json()["choices"][0]["message"]["content"]
            log_fn(f"  [ai] Perplexity: HTTP {r.status_code}")
        except Exception as e:
            log_fn(f"  [ai] Perplexity failed: {str(e)[:100]}")
    return ""


def ai_leads_from_text(text: str, config: AppConfig) -> list[CompanyLead]:
    """Turn an AI answer (JSON array, or any text with emails) into validated leads."""
    roles = config.search.roles
    default_role = roles[0] if roles else "Software Engineer"
    excluded = config.search.excluded_domains
    leads: list[CompanyLead] = []
    items = _extract_json_array(text)
    seen: set[str] = set()
    for it in items:
        email_field = str(it.get("email") or it.get("hr_email") or "")
        domain = normalize_domain(str(it.get("domain") or it.get("website") or "")) or None
        ranked = extract_and_rank_emails(email_field, domain, config.search.allow_generic_inbox)
        if not ranked:
            continue
        em = ranked[0]
        if em in seen or is_excluded_domain(em, excluded) or is_excluded_domain(domain or "", excluded):
            continue
        seen.add(em)
        leads.append(CompanyLead(str(it.get("company") or it.get("name") or "").strip()
                                 or _brand_from_domain(em.split("@", 1)[1]),
                                 str(it.get("role") or default_role)[:80], "ai_search",
                                 domain or em.split("@", 1)[1], None, em))
    if not items:  # model ignored the JSON instruction: salvage any emails in the prose
        for l in parse_pasted_leads(text, default_role, excluded, "ai_search"):
            if l.domain and l.hr_email not in seen and extract_and_rank_emails(
                    l.hr_email, l.domain, config.search.allow_generic_inbox):
                seen.add(l.hr_email)
                leads.append(l)
    return leads


def fetch_ai_web_search_leads(client: httpx.Client, config: AppConfig, db: StateDB,
                              limit: int, log_fn=print) -> list[CompanyLead]:
    """Ask an AI model with live web search for ~50 hiring contacts (2 prompts x 25)."""
    exclude = list(config.search.excluded_domains) + db.get_known_domains(150)
    per_prompt = max(10, min(30, limit // 2 or 25))
    prompts = [
        _ai_prompt(config, per_prompt, "software product, SaaS, fintech and IT-services companies in "
                   "Pune, Bangalore, Hyderabad, Ahmedabad and Gurgaon", exclude),
        _ai_prompt(config, per_prompt, "startups and mid-size tech companies hiring remotely from India "
                   "or in other Indian cities", exclude),
    ]
    leads: list[CompanyLead] = []
    seen: set[str] = set()
    for p in prompts:
        for l in ai_leads_from_text(_ai_call(client, config, p, log_fn), config):
            if l.hr_email not in seen:
                seen.add(l.hr_email)
                leads.append(l)
    return leads[:max(limit, 50)]


def load_custom_companies(file_path: Path, default_role: str = "",
                          excluded_domains: list | None = None) -> list[CompanyLead]:
    leads: list[CompanyLead] = []
    if not file_path.is_file():
        return leads
    for line in file_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "@" in line:
            leads.extend(parse_pasted_leads(line, default_role or "Software Engineer",
                                            excluded_domains, "custom"))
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


def _email_belongs(email: str, domain: str) -> bool:
    """Accept an email found on `domain`'s site only if it is that company's, or a hiring inbox."""
    local, em_dom = email.rsplit("@", 1)
    if em_dom == domain or em_dom.endswith("." + domain) or domain.endswith("." + em_dom):
        return True
    return re.split(r"[.\-_+]", local)[0] in HIRING_LOCAL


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
    emails = [e for e in emails if _email_belongs(e, domain)]
    return (emails[0] if emails else None), careers_url


def _lookup_verified_registry(domain: str | None) -> tuple[str, str, int] | None:
    """Return (official_name, type, approx_employees) if domain or its parent is in VERIFIED_COMPANIES."""
    if not domain:
        return None
    d = domain.lower().strip()
    if d in VERIFIED_COMPANIES:
        return VERIFIED_COMPANIES[d]
    for k, v in VERIFIED_COMPANIES.items():
        if d.endswith("." + k):
            return v
    return None


def _is_staffing_agency(company_name: str, domain: str | None) -> bool:
    blob = f"{company_name or ''} {domain or ''}".lower()
    return any(p in blob for p in _STAFFING_DOMAIN_PATTERNS)


def verify_company_leads(
    leads: list[CompanyLead],
    config: AppConfig,
    client: httpx.Client | None = None,
    log_fn=print,
) -> list[CompanyLead]:
    """Verify every discovered lead is a reliable, well-known product/service company with >= min_employees.

    - Known companies in VERIFIED_COMPANIES pass immediately (and get their official company name).
    - Staffing/recruiting agencies are rejected immediately.
    - Unknown companies are batch-verified using web-grounded LLM search; any company that cannot
      be verified as a reputable product/service company with >= min_employees is rejected (fail-closed).
    """
    if not leads:
        return []
    if not getattr(config.search, "verify_companies", True):
        return leads

    min_emp = max(100, int(getattr(config.search, "min_employees", 500) or 500))
    verified: list[CompanyLead] = []
    to_check: list[CompanyLead] = []

    for lead in leads:
        if lead.source in ("custom", "pasted"):
            verified.append(lead)
            continue
        dom = (lead.domain or (lead.hr_email.split("@", 1)[1] if lead.hr_email and "@" in lead.hr_email else "")).lower()
        if _is_staffing_agency(lead.company_name, dom):
            log_fn(f"  [skip] {lead.company_name} ({dom}): staffing/recruiting agency")
            continue
        reg = _lookup_verified_registry(dom)
        if reg:
            official_name, ctype, emp = reg
            if emp >= min_emp:
                lead.company_name = official_name
                verified.append(lead)
                continue
        to_check.append(lead)

    if not to_check:
        return verified

    has_llm = bool(config.gemini_api_key or config.openai_api_key or config.perplexity_api_key)
    if not has_llm:
        for lead in to_check:
            dom = lead.domain or (lead.hr_email.split("@", 1)[1] if lead.hr_email and "@" in lead.hr_email else "")
            log_fn(f"  [skip] {lead.company_name} ({dom}): unverified company (no LLM key to verify size/reputation)")
        return verified

    own_client = client is None
    if own_client:
        client = httpx.Client(headers={"User-Agent": UA}, follow_redirects=True, timeout=30)
    try:
        batch_size = 15
        for start in range(0, len(to_check), batch_size):
            batch = to_check[start:start + batch_size]
            items_desc = "\n".join(
                f"- name: {l.company_name} | domain: {l.domain or (l.hr_email.split('@', 1)[1] if l.hr_email else '')}"
                for l in batch
            )
            prompt = (
                "Use web search to verify each company below. A candidate only wants to apply to RELIABLE, "
                f"well-known product-based or IT service-based companies with at least {min_emp} employees "
                "(ideally 500-1000+ employees or established mid/large tech firms).\n"
                "STRICT REJECTION CRITERIA:\n"
                "- Reject if the company is unknown/obscure or people rarely know it.\n"
                f"- Reject if employee count is below {min_emp} or cannot be verified.\n"
                "- Reject if it is a staffing, recruiting, placement, or manpower agency.\n\n"
                f"Companies to verify:\n{items_desc}\n\n"
                "Reply with ONLY a JSON array (no prose, no markdown) with one object per company:\n"
                '[{"domain": "example.com", "verified": true, "official_name": "Example Corp", '
                '"type": "product|service|staffing|unknown", "estimated_employees": 1200, "reason": "short note"}]'
            )
            raw = _ai_call(client, config, prompt, log_fn)
            verdicts = {
                str(it.get("domain") or "").lower().strip(): it
                for it in _extract_json_array(raw)
                if it.get("domain")
            }
            for lead in batch:
                dom = (lead.domain or (lead.hr_email.split("@", 1)[1] if lead.hr_email and "@" in lead.hr_email else "")).lower()
                v = verdicts.get(dom)
                if not v:
                    log_fn(f"  [skip] {lead.company_name} ({dom}): unverified company (not confirmed)")
                    continue
                ctype = str(v.get("type") or "").lower().strip()
                try:
                    emp = int(re.sub(r"[^0-9]", "", str(v.get("estimated_employees") or "0")) or "0")
                except ValueError:
                    emp = 0
                is_ok = bool(v.get("verified")) and ctype in ("product", "service") and emp >= min_emp
                if is_ok:
                    official = str(v.get("official_name") or "").strip()
                    if official and 2 <= len(official) <= 60:
                        lead.company_name = official
                    verified.append(lead)
                else:
                    reason = str(v.get("reason") or f"type={ctype or 'unknown'}, employees={emp}")
                    log_fn(f"  [skip] {lead.company_name} ({dom}): rejected ({reason})")
    finally:
        if own_client and client is not None:
            client.close()
    return verified


def discover_hiring_companies(config: AppConfig, db: StateDB, target_email_count: int,
                              log_fn=print) -> tuple[list[CompanyLead], list[CompanyLead]]:
    """Returns (email_leads, careers_only_leads). Stops early once enough emails are found."""
    from .personalizer import normalize_target_role

    s = config.search
    excluded = list(s.excluded_domains or [])
    per_source = max(s.max_leads_to_scan, 20)
    known_domains = set(db.get_known_domains(500))
    email_leads: list[CompanyLead] = []
    careers_only: list[CompanyLead] = []
    seen_names: set[str] = set()
    seen_emails: set[str] = set()
    scanned = 0
    ai_keys = bool(config.gemini_api_key or config.openai_api_key or config.perplexity_api_key)

    def blocked(l: CompanyLead) -> bool:
        if is_excluded_domain(l.domain or "", excluded) or is_excluded_domain(l.hr_email or "", excluded):
            return True
        if l.hr_email and (l.hr_email.lower() in seen_emails or db.is_email_known(l.hr_email)):
            return True
        return bool(l.domain and l.source != "custom" and db.is_domain_known(l.domain))

    with httpx.Client(headers={"User-Agent": UA}, follow_redirects=True, timeout=15) as client:
        sources = {
            "custom": lambda: load_custom_companies(config.path(s.custom_companies_file),
                                                    s.roles[0] if s.roles else "", excluded),
            "ai_search": lambda: fetch_ai_web_search_leads(client, config, db, per_source, log_fn),
            "linkedin_posts": lambda: fetch_linkedin_hiring_posts(config, per_source),
            "india_it": lambda: fetch_india_it_companies(client, s.roles, per_source, known_domains),
            "hn_hiring": lambda: fetch_hn_who_is_hiring(client, s.roles, per_source),
            "remotive": lambda: fetch_remotive_jobs(client, s.roles, per_source),
            "arbeitnow": lambda: fetch_arbeitnow_jobs(client, s.roles, per_source),
            "jobicy": lambda: fetch_jobicy_jobs(client, s.roles, per_source),
        }
        for name in s.sources:
            if len(email_leads) >= target_email_count:
                break
            fn = sources.get(name)
            if not fn:
                continue
            if name == "ai_search" and not ai_keys:
                log_fn("  [tip] ai_search skipped: set GEMINI_API_KEY (free: aistudio.google.com/apikey), "
                       "OPENAI_API_KEY or PERPLEXITY_API_KEY in .env - or paste ChatGPT's email list into "
                       "'./run.sh ui' / './run.sh import'.")
                continue
            try:
                got = fn()
                log_fn(f"  source {name}: {len(got)} leads")
            except Exception as e:  # network hiccup must not stop other sources
                log_fn(f"  [warn] source {name} failed: {e}")
                continue

            got.sort(key=lambda l: (l.source != "custom", not l.hr_email))
            ready: list[CompanyLead] = []
            to_crawl: list[CompanyLead] = []
            for lead in got:
                key = _slug(lead.company_name)
                if not key or key in seen_names or blocked(lead):
                    continue
                seen_names.add(key)
                if lead.hr_email:
                    ready.append(lead)
                elif scanned < s.max_leads_to_scan:
                    scanned += 1
                    to_crawl.append(lead)

            def enrich(lead: CompanyLead) -> CompanyLead:
                try:
                    if not lead.domain:
                        lead.domain = resolve_domain_from_name(client, lead.company_name)
                    if lead.domain and not is_excluded_domain(lead.domain, excluded) \
                            and not db.is_domain_known(lead.domain):
                        email, careers = crawl_company_for_contacts(client, lead.domain,
                                                                    s.allow_generic_inbox)
                        lead.hr_email = email
                        lead.careers_url = lead.careers_url or careers
                except Exception as e:
                    log_fn(f"  [warn] crawl failed for {lead.company_name}: {e}")
                return lead

            if to_crawl:
                with ThreadPoolExecutor(max_workers=6) as ex:
                    crawled = list(ex.map(enrich, to_crawl))
            else:
                crawled = []
            candidates: list[CompanyLead] = []
            for lead in ready + crawled:
                if lead.hr_email:
                    if blocked(lead):
                        continue
                    lead.role_title = normalize_target_role(lead.role_title, config)
                    seen_emails.add(lead.hr_email.lower())
                    candidates.append(lead)
                elif lead.careers_url:
                    careers_only.append(lead)
                    log_fn(f"  ~ {lead.company_name}: careers page only ({lead.careers_url})")
            verified_companies = verify_company_leads(candidates, config, client, log_fn)
            for lead in verify_leads_mx(verified_companies, log_fn):
                if len(email_leads) >= target_email_count:
                    break
                email_leads.append(lead)
                log_fn(f"  + {lead.company_name}: {lead.hr_email} ({lead.role_title})")
    return email_leads, careers_only
