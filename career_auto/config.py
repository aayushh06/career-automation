"""Configuration loading (config.yaml + .env) and safe template rendering."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        os.environ.setdefault(k.strip(), v)


class SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def render_template(template: str, **kwargs) -> str:
    """Format a template; unknown placeholders / stray braces never raise."""
    try:
        return template.format_map(SafeDict(**kwargs))
    except (ValueError, IndexError, KeyError, AttributeError):
        out = template
        for k, v in kwargs.items():
            out = out.replace("{" + k + "}", str(v))
        return out


_DOMAIN_HOOKS = [
    (("fintech", "credit", "payment", "bank", "lending", "finance", "insurance", "insurtech", "wealth"),
     "Modern financial and credit infrastructure demands rock-solid backend reliability, and I am eager "
     "to contribute my Java/SQL foundation and analytical problem-solving mindset to a sharp engineering team like {company}."),
    (("ai", "ml", "machine learning", "llm", "data", "analytics", "genai"),
     "Modern AI and data platforms demand scalable, low-latency backend pipelines, and I am eager "
     "to contribute my Java/Python/SQL foundation and automation mindset to a sharp engineering team like {company}."),
    (("automation", "qa", "testing", "rpa", "workflow", "playwright", "selenium", "devtools"),
     "Modern engineering teams rely on rock-solid tooling and workflow automation, and I am eager "
     "to contribute my Java, Python/Playwright, and Power Platform automation experience to {company}."),
    (("saas", "cloud", "enterprise", "platform", "b2b", "erp", "crm"),
     "Modern enterprise platforms demand reliable APIs and clean architecture, and I am eager "
     "to contribute my Java, Spring Boot, and automation foundation to a sharp engineering team like {company}."),
]


def tailor_domain_hook(company_name: str, context_text: str = "") -> str:
    """Return a domain-tailored sentence based on what the company does."""
    blob = f"{company_name} {context_text}".lower()
    company = company_name or "your team"
    for keywords, hook in _DOMAIN_HOOKS:
        if any(k in blob for k in keywords):
            return hook.format(company=company)
    return (f"Building reliable, scalable software demands strong backend engineering, and I am eager "
            f"to contribute my Java/SQL foundation and analytical problem-solving mindset to a sharp engineering team like {company}.")


@dataclass
class ProfileConfig:
    sender_name: str = "Your Name"
    sender_title: str = "Java Backend Developer & Automation Specialist"
    skills: str = "Java, Spring Boot, REST APIs, Python, Playwright, Selenium, SQL"
    phone: str = ""
    email: str = ""
    portfolio_url: str = ""
    linkedin_profile_url: str = ""
    resume_path: str = "./resume.pdf"
    agents_md_path: str = "~/.gemini/config/AGENTS.md"


@dataclass
class SearchConfig:
    roles: list = field(default_factory=lambda: [
        "Java Backend Developer",
        "Automation Specialist",
        "AI Engineer",
    ])
    locations: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    custom_companies_file: str = "./custom_companies.txt"
    allow_generic_inbox: bool = False
    max_leads_to_scan: int = 80
    ai_batch_size: int = 50
    verify_companies: bool = True
    min_employees: int = 500
    excluded_domains: list = field(default_factory=lambda: ["tcs.com", "tataconsultancyservices.com"])


@dataclass
class EmailConfig:
    enabled: bool = True
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    daily_limit: int = 50
    min_delay_sec: float = 20
    max_delay_sec: float = 45
    use_ai_personalization: bool = True
    subject_template: str = "Inquiry Regarding {role} Opportunities at {company_name} - {sender_name}"
    body_template: str = "Hi {company_name} team,\n\nI'd love to explore {role} opportunities.\n\n{sender_name}"


@dataclass
class LinkedInConfig:
    enabled: bool = True
    default_count: int = 20
    daily_limit: int = 20
    skip_existing_chats: bool = True
    max_pages_per_run: int = 60
    headless: bool = False
    profile_dir: str = "./.browser_profile"
    min_delay_sec: float = 20
    max_delay_sec: float = 45
    use_ai_personalization: bool = True
    message_template: str = "Hi {first_name}, I'm exploring opportunities - is your team hiring?"


@dataclass
class AppConfig:
    base_dir: Path
    profile: ProfileConfig
    search: SearchConfig
    email: EmailConfig
    linkedin: LinkedInConfig
    smtp_email: str = ""
    smtp_password: str = ""
    gemini_api_key: str = ""
    openai_api_key: str = ""
    perplexity_api_key: str = ""

    def path(self, p: str) -> Path:
        pp = Path(p).expanduser()
        if pp.is_absolute():
            if pp.exists():
                return pp
            rel_candidate = (self.base_dir / p.lstrip("/")).resolve()
            if rel_candidate.exists():
                return rel_candidate
            return pp
        return (self.base_dir / pp).resolve()


def _build(cls, data):
    data = data or {}
    names = cls.__dataclass_fields__.keys()
    return cls(**{k: v for k, v in data.items() if k in names})


def load_config(config_path: Path | None = None) -> AppConfig:
    config_path = config_path or (BASE_DIR / "config.yaml")
    base_dir = config_path.parent
    load_dotenv(base_dir / ".env")
    raw: dict = {}
    if config_path.is_file():
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    local_path = base_dir / "config.local.yaml"
    if local_path.is_file():
        local_raw = yaml.safe_load(local_path.read_text(encoding="utf-8")) or {}
        for section, vals in local_raw.items():
            if isinstance(vals, dict) and isinstance(raw.get(section), dict):
                raw[section] = {**raw[section], **vals}
            else:
                raw[section] = vals
    return AppConfig(
        base_dir=base_dir,
        profile=_build(ProfileConfig, raw.get("profile")),
        search=_build(SearchConfig, raw.get("search")),
        email=_build(EmailConfig, raw.get("email")),
        linkedin=_build(LinkedInConfig, raw.get("linkedin")),
        smtp_email=os.environ.get("SMTP_EMAIL", "").strip(),
        smtp_password=os.environ.get("SMTP_APP_PASSWORD", "").replace(" ", "").strip(),
        gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
        openai_api_key=os.environ.get("OPENAI_API_KEY", "").strip(),
        perplexity_api_key=os.environ.get("PERPLEXITY_API_KEY", "").strip(),
    )
