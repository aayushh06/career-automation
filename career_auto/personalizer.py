"""LLM-powered personalized LinkedIn message generator grounded in AGENTS.md."""
from __future__ import annotations

import re
from pathlib import Path

import httpx

from .config import AppConfig, render_template, tailor_domain_hook

_DEFAULT_AGENTS_PATHS = (
    Path("AGENTS.md"),
    Path.home() / ".gemini" / "config" / "AGENTS.md",
    Path.home() / ".gemini" / "AGENTS.md",
)

_GEMINI_TEXT_MODELS_CACHE: list[str] = []

_AI_CLICHE_PATTERNS = (
    (re.compile(r"\s*\u2014\s*"), ", "),  # em-dash -> natural comma
    (re.compile(r"\s*\u2013\s*"), " - "),
)


def load_agents_context(config: AppConfig) -> str:
    """Load candidate profile & preferences from AGENTS.md, plus config.yaml profile."""
    candidates: list[Path] = []
    agents_path = getattr(config.profile, "agents_md_path", "") or ""
    if agents_path.strip():
        candidates.append(config.path(agents_path.strip()))
    candidates.append(config.base_dir / "AGENTS.md")
    candidates.extend(_DEFAULT_AGENTS_PATHS)

    agents_text = ""
    for p in candidates:
        try:
            if p.is_file():
                agents_text = p.read_text(encoding="utf-8").strip()
                if agents_text:
                    break
        except OSError:
            continue

    profile_summary = (
        f"Name: {config.profile.sender_name}\n"
        f"Title: {config.profile.sender_title}\n"
        f"Skills: {config.profile.skills}\n"
        f"Target Roles: {', '.join(config.search.roles)}\n"
        f"GitHub: {config.profile.portfolio_url}\n"
        f"LinkedIn: {config.profile.linkedin_profile_url}"
    )
    if agents_text:
        return f"{agents_text}\n\n---\nAdditional profile config:\n{profile_summary}"
    return profile_summary


def _gemini_models(client: httpx.Client, api_key: str) -> list[str]:
    if _GEMINI_TEXT_MODELS_CACHE:
        return _GEMINI_TEXT_MODELS_CACHE
    try:
        r = client.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": api_key},
            timeout=15,
        )
        if r.status_code == 200:
            raw = [
                m["name"].split("/", 1)[-1]
                for m in r.json().get("models", [])
                if "generateContent" in (m.get("supportedGenerationMethods") or [])
                and "flash" in m.get("name", "").lower()
                and not any(
                    x in m.get("name", "").lower()
                    for x in ("tts", "image", "omni", "preview", "latest", "2.5")
                )
            ]
            if raw:
                # Prefer fast flash-lite / flash models (3.5-flash-lite works reliably on free tier)
                def _ver_key(name: str):
                    if name == "gemini-3.5-flash-lite":
                        return (1, [99])
                    nums = [int(n) for n in re.findall(r"\d+", name)]
                    return (0, nums)

                raw.sort(key=_ver_key, reverse=True)
                _GEMINI_TEXT_MODELS_CACHE.extend(raw[:4])
                return _GEMINI_TEXT_MODELS_CACHE
    except Exception:
        pass
    return ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.1-flash-lite"]


def _build_prompt(
    agents_context: str,
    first_name: str,
    full_name: str,
    headline: str,
    company_name: str,
    sender_name: str = "the candidate",
) -> str:
    has_company = bool(company_name and company_name.lower() not in ("your team", "unknown"))
    company_line = company_name if has_company else "(not explicitly stated; use headline context if clear)"
    return (
        f"You are writing a short, attention-grabbing LinkedIn DM as {sender_name}.\n\n"
        f"=== CANDIDATE PROFILE (from AGENTS.md / config) ===\n{agents_context}\n\n"
        "=== KEY RESUME PROJECTS (ALL CONCEPTUALIZED & BUILT FROM SCRATCH BY THE CANDIDATE) ===\n"
        "- Assist enterprise platform\n"
        "- Employee Safety Workflow Portal\n"
        "- Python/Playwright automation framework\n\n"
        "=== RECIPIENT ===\n"
        f"First name: {first_name}\n"
        f"Full name: {full_name}\n"
        f"Headline: {headline or '(not provided)'}\n"
        f"Company: {company_line}\n\n"
        "=== STYLE & STRUCTURE ===\n"
        "Exact layout:\n"
        f"Hi {first_name}, great connecting!\n"
        f"<Paragraph 1: Introduce {sender_name} directly using the candidate profile above, "
        "highlighting the parts of their stack (Java/Spring Boot backend, Python + Playwright/Selenium automation, "
        "Agentic AI / LLMs / RAG) that best fit the recipient's company domain. Keep it direct and grounded.>\n\n"
        "<Paragraph 2: Highlight their builder mindset — brainstorming, critical thinking, exploring, and creating new ideas "
        "from scratch — backed by their real resume projects (Assist enterprise platform, Employee Safety Workflow Portal, "
        "and Python/Playwright automation framework). Close naturally mentioning the attached resume and asking if they are "
        "open to a quick chat for any relevant engineering role.>\n\n"
        "=== STRICT RULES ===\n"
        f"- First line MUST be just: Hi {first_name}, great connecting! followed by a single newline, then Paragraph 1.\n"
        "- Separate Paragraph 1 and Paragraph 2 with ONE blank line.\n"
        "- ZERO buttering up or flattery (no 'Awesome to link up with someone driving...', no 'Happy to connect with someone scaling...', "
        "no 'really caught my eye', no complimenting their company or role).\n"
        "- NEVER explain what the recipient's company does (no 'Given X is a leader in...', no 'Since X focuses on...'). "
        "Simply emphasize the skills from the candidate's stack that fit their domain.\n"
        "- Total length: 75 to 110 words.\n"
        f"- Sound 100% like {sender_name} writing it themselves: direct, confident, natural, varied phrasing across messages.\n"
        "- NEVER use em-dashes, bullet points, markdown, quotes, subject lines, or sign-off blocks.\n"
        "- NEVER use AI clichés ('I hope this message finds you well', 'thrilled', 'delighted', 'passionate', "
        "'rock-solid', 'cutting-edge', 'leverage', 'synergy', 'aligns seamlessly', 'eager to contribute').\n"
        "- Return ONLY the formatted message text and nothing else."
    )


def format_two_paragraphs(raw: str) -> str:
    """Clean LLM output and enforce exactly 2 well-formatted paragraphs."""
    text = (raw or "").strip()
    # Strip markdown code fences or surrounding quotes if any
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    # Remove any markdown bold/italic markers
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"__(.*?)__", r"\1", text)
    for rx, repl in _AI_CLICHE_PATTERNS:
        text = rx.sub(repl, text)

    # Split into non-empty blocks while preserving single-newline greeting line inside block 1
    raw_blocks = [b.strip() for b in re.split(r"\n\s*\n+", text) if b.strip()]
    paras: list[str] = []
    for b in raw_blocks:
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in b.splitlines() if ln.strip()]
        paras.append("\n".join(lines))

    if len(paras) == 1:
        lines = [l.strip() for l in paras[0].splitlines() if l.strip()]
        if len(lines) >= 3 and len(lines[0].split()) <= 5:
            paras = [f"{lines[0]}\n{' '.join(lines[1:-1])}", lines[-1]]
        elif len(lines) >= 2:
            paras = [" ".join(lines[:-1]), lines[-1]]
        else:
            sents = re.split(r"(?<=[.!?])\s+", paras[0])
            if len(sents) >= 2:
                cut = max(1, len(sents) - 1) if len(sents) <= 3 else (len(sents) + 1) // 2
                paras = [" ".join(sents[:cut]), " ".join(sents[cut:])]
    elif len(paras) > 2:
        if len(paras[0].split()) <= 5:
            # Greeting was followed by a blank line: attach it with a single newline above paragraph 1
            paras = [f"{paras[0]}\n{paras[1]}", " ".join(paras[2:])]
        else:
            paras = [paras[0], " ".join(paras[1:])]
    return "\n\n".join(paras).strip()


def _call_llm(config: AppConfig, prompt: str, log_fn=print) -> str:
    """Call the first configured LLM provider."""
    with httpx.Client(timeout=30) as client:
        if config.gemini_api_key:
            for model in _gemini_models(client, config.gemini_api_key):
                payload: dict = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.85},
                }
                try:
                    r = client.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        headers={"x-goog-api-key": config.gemini_api_key},
                        json=payload,
                        timeout=20,
                    )
                    if r.status_code != 200:
                        continue
                    parts = (r.json().get("candidates") or [{}])[0].get("content", {}).get("parts", [])
                    text = "\n".join(p.get("text", "") for p in parts if p.get("text") and not p.get("thought"))
                    if text.strip():
                        return text.strip()
                except Exception as e:
                    log_fn(f"  [personalizer] Gemini {model} failed: {str(e)[:80]}")

        if config.openai_api_key:
            for model in ("gpt-4o-mini", "gpt-4o"):
                try:
                    r = client.post(
                        "https://api.openai.com/v1/responses",
                        headers={"Authorization": f"Bearer {config.openai_api_key}"},
                        json={
                            "model": model,
                            "tools": [{"type": "web_search_preview"}],
                            "temperature": 0.85,
                            "input": prompt,
                        },
                        timeout=45,
                    )
                    if r.status_code != 200:
                        continue
                    data = r.json()
                    if data.get("output_text"):
                        return data["output_text"].strip()
                    chunks = [
                        c.get("text", "")
                        for o in data.get("output", [])
                        for c in (o.get("content") or [])
                        if isinstance(c, dict)
                    ]
                    if any(chunks):
                        return "\n".join(chunks).strip()
                except Exception as e:
                    log_fn(f"  [personalizer] OpenAI {model} failed: {str(e)[:80]}")

        if config.perplexity_api_key:
            try:
                r = client.post(
                    "https://api.perplexity.ai/chat/completions",
                    headers={"Authorization": f"Bearer {config.perplexity_api_key}"},
                    json={
                        "model": "sonar",
                        "temperature": 0.85,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                    timeout=45,
                )
                if r.status_code == 200:
                    return r.json()["choices"][0]["message"]["content"].strip()
            except Exception as e:
                log_fn(f"  [personalizer] Perplexity failed: {str(e)[:80]}")
    return ""


def generate_linkedin_message(
    config: AppConfig,
    first_name: str,
    full_name: str,
    headline: str,
    company_name: str,
    log_fn=print,
) -> str:
    """Generate a personalized, human-sounding 2-paragraph LinkedIn message."""
    use_ai = getattr(config.linkedin, "use_ai_personalization", True)
    has_llm = bool(config.gemini_api_key or config.openai_api_key or config.perplexity_api_key)

    if use_ai and has_llm:
        agents_ctx = load_agents_context(config)
        prompt = _build_prompt(
            agents_ctx, first_name, full_name, headline, company_name,
            sender_name=config.profile.sender_name,
        )
        raw = _call_llm(config, prompt, log_fn=log_fn)
        if raw:
            formatted = format_two_paragraphs(raw)
            if len(formatted.split()) >= 20:
                return formatted

    # Graceful fallback if LLM is disabled or unreachable
    fallback = render_template(
        config.linkedin.message_template,
        first_name=first_name,
        full_name=full_name,
        company_name=company_name,
        domain_hook=tailor_domain_hook(company_name, headline),
        sender_name=config.profile.sender_name,
        sender_title=config.profile.sender_title,
        skills=config.profile.skills,
        phone=config.profile.phone,
        linkedin_profile_url=config.profile.linkedin_profile_url,
        portfolio_url=config.profile.portfolio_url,
    )
    return format_two_paragraphs(fallback)


_RESUME_PROJECTS_DETAIL = """\
1. Assist (Enterprise Workflow & RBAC Platform): Conceptualized and architected from scratch using Java, Spring Boot, Spring Security (JWT, RBAC), Hibernate/JPA, and ReactJS backed by a normalized 16+ table MySQL schema (indexed joins, DTO projections, server-side pagination, dynamic search/filtering, centralized @ControllerAdvice exception handling) to power document/mailer automation, audit logging, and multi-team approval workflows.
2. Employee Safety Workflow Portal: Conceptualized and built from scratch to digitize after-hours employee requests via dynamic forms, employee database integration, Role-Based Access Control (RBAC), and automated stakeholder email routing.
3. Enterprise Browser & Workflow Automation Framework: Conceptualized and developed from scratch using Python, Playwright, and Selenium WebDriver (Page Object Model) with explicit wait strategies, resilient DOM locators, and structured assertions across 3 workflow stages — cutting end-to-end execution from ~60 minutes to ~5 minutes (92% time reduction; 12x faster), and alongside Power Platform automation saving ~20 hours/week for 50+ users."""

_BOGUS_ROLE_MARKERS = (
    "dp-100", "dp100", "clf-c02", "azure", "aws", "hibernate", "jpa",
    "mysql", "rest api", "react", "angular", "hiring", "@",
)

_FORMAL_FALLBACK_SUBJECTS = (
    "Inquiry Regarding {role_phrase} Opportunities at {company_name} - {sender_name}",
    "Exploring {role_phrase} Roles at {company_name} | {sender_name}",
    "Interest in {role_phrase} Opportunities at {company_name} - {sender_name}",
    "Engineering Opportunities ({role_phrase}) at {company_name} - {sender_name}",
)


def normalize_target_role(role: str, config: AppConfig | None = None) -> str:
    """Map raw/noisy role labels to clean formal target roles (never cert/tool titles like 'Azure DP-100 Developer')."""
    r = (role or "").strip()
    low = r.lower()
    if not r or any(m in low for m in _BOGUS_ROLE_MARKERS):
        return "Java Backend, Automation & AI Engineering"
    if "&" in low and "java" in low and ("automation" in low or "ai" in low):
        return "Java Backend, Automation & AI Engineering"
    if any(k in low for k in ("ai", "ml", "machine learning", "nlp", "llm", "genai", "rag", "agentic")):
        return "AI Engineer"
    if any(k in low for k in ("automation", "playwright", "selenium", "sdet", "rpa", "qa")):
        return "Automation Specialist"
    if any(k in low for k in ("java", "spring", "backend", "back-end")):
        return "Java Backend Developer"
    if any(k in low for k in ("software", "full stack", "fullstack", "python")):
        return "Java Backend, Automation & AI Engineering"
    return "Java Backend, Automation & AI Engineering"


def _fallback_subject(company_name: str, role_phrase: str, sender_name: str) -> str:
    """Deterministic varied formal subject line when LLM subject is unavailable."""
    idx = sum(ord(ch) for ch in (company_name or "").lower()) % len(_FORMAL_FALLBACK_SUBJECTS)
    return _FORMAL_FALLBACK_SUBJECTS[idx].format(
        company_name=company_name,
        role_phrase=role_phrase,
        sender_name=sender_name,
    )


def _build_email_prompt(
    agents_context: str,
    company_name: str,
    role: str,
    raw_context: str = "",
    sender_name: str = "the candidate",
) -> str:
    extra_ctx = f"\nHiring post / job snippet:\n{raw_context[:600]}\n" if (raw_context or "").strip() else ""
    return (
        f"You are writing a formal, thoughtful, human-sounding cold outreach email from {sender_name} to a hiring team.\n\n"
        f"=== CANDIDATE PROFILE (from AGENTS.md / config) ===\n{agents_context}\n\n"
        "=== CANDIDATE TARGET ROLES ===\n"
        "1. Java Backend Developer (Java, Spring Boot, Spring Security JWT/RBAC, Hibernate/JPA, MySQL, REST APIs)\n"
        "2. Automation Specialist (Python, Playwright, Selenium WebDriver, Page Object Model, Power Platform)\n"
        "3. AI Engineer (Machine Learning, NLP, LLMs, RAG, LangChain, Hugging Face, Agentic AI)\n\n"
        f"=== REAL RESUME PROJECTS (ALL CONCEPTUALIZED & BUILT FROM SCRATCH BY THE CANDIDATE) ===\n{_RESUME_PROJECTS_DETAIL}\n\n"
        "=== TARGET ===\n"
        f"Company: {company_name}\n"
        f"Suggested Role Focus: {role}\n"
        f"{extra_ctx}\n"
        "=== TASK ===\n"
        "Think about what kind of engineering work fits this company best, then write BOTH:\n"
        "1. A formal, polished, unique Subject line (on the very first line as: Subject: ...)\n"
        "2. A formal, well-structured email body (NO signature block at the end — the signature is appended automatically)\n\n"
        "=== SUBJECT LINE RULES ===\n"
        "- MUST be formal, natural, and varied (NEVER use a robotic template like 'Application for X at Y', and NEVER write 'Azure DP-100 Developer').\n"
        "- Keep it 7 to 14 words, professional, and include the company name and relevant role(s) among Java Backend, Automation, and AI Engineering.\n"
        "- Examples of good formal style (vary wording naturally, do not copy verbatim): "
        f"'Inquiry Regarding Java Backend & AI Engineering Opportunities at <Company> - {sender_name}', "
        "'Exploring Backend, Automation & AI Engineering Roles at <Company>', "
        f"'Interest in Java Backend & Automation Specialist Opportunities at <Company> | {sender_name}'.\n\n"
        "=== EMAIL BODY STRUCTURE & STYLE RULES ===\n"
        f"- Formal greeting: 'Dear {company_name} Hiring Team,' (or 'Dear {company_name} Talent Acquisition Team,').\n"
        f"- Paragraph 1 (2-3 sentences): Formal, direct introduction as {sender_name} using the candidate profile above, "
        "expressing interest in Java Backend Developer, Automation Specialist, and AI Engineer opportunities at the company, "
        "highlighting the most relevant parts of their stack "
        "(Java/Spring Boot/MySQL, Python + Playwright/Selenium automation, Machine Learning / NLP / LLMs / RAG / Agentic AI).\n"
        "- Paragraph 2 (2-3 sentences): Briefly describe their engineering mindset — first-principles problem solving, "
        "identifying operational bottlenecks, and designing systems end to end from scratch.\n"
        "- Project highlights (3 concise, scannable hyphen bullet points — one for each of the 3 real projects above, "
        "including concrete architecture details and real metrics like 16+ table MySQL, JWT/RBAC, 60 min -> 5 min / 92% "
        "time reduction, ~20 hours/week saved for 50+ users). Emphasize angles that fit the company.\n"
        "- Closing paragraph (1-2 sentences): Formally note the attached resume and offer a brief conversation if there is a relevant opening.\n"
        "- Total body length: 185 to 250 words.\n"
        "- ZERO buttering up or flattery (no 'impressed by', no 'I admire your company', no lecturing about what their company does).\n"
        "- NEVER use em-dashes, markdown bold/italics (** or __), quotes, or AI clichés ('I hope this email finds you well', "
        "'thrilled', 'delighted', 'passionate', 'rock-solid', 'cutting-edge', 'leverage', 'synergy', 'aligns seamlessly').\n"
        "- Output format:\n"
        "Subject: <your formal subject line>\n\n"
        "<your plain-text email body without signature block>"
    )


def format_cold_email_body(raw: str, sender_name: str = "") -> str:
    """Clean LLM email body output (strip markdown/em-dashes, keep clean paragraph spacing)."""
    text = (raw or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    text = re.sub(r"(?im)^subject:.*\n+", "", text).strip()
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"__(.*?)__", r"\1", text)
    for rx, repl in _AI_CLICHE_PATTERNS:
        text = rx.sub(repl, text)
    # Remove any accidental trailing sign-off since we append the canonical signature
    first_tok = re.escape((sender_name or "").strip().split()[0]) if (sender_name or "").strip() else r"[A-Za-z]+"
    text = re.sub(
        rf"(?is)\n+(?:best regards|regards|thanks|sincerely|warm regards),?\s*\n+{first_tok}.*$",
        "",
        text,
    ).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def parse_llm_email_output(raw: str, sender_name: str = "") -> tuple[str, str]:
    """Extract (subject, cleaned_body) from LLM email response."""
    text = (raw or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    subj = ""
    m = re.match(r"(?i)^subject\s*:\s*(.+?)(?:\r?\n|$)", text)
    if m:
        cand = m.group(1).strip().strip('"\'*`')
        cand = re.sub(r"\*\*(.*?)\*\*", r"\1", cand)
        for rx, repl in _AI_CLICHE_PATTERNS:
            cand = rx.sub(repl, cand)
        cand = re.sub(r"\s+", " ", cand).strip()
        if 10 <= len(cand) <= 130 and "dp-100" not in cand.lower():
            subj = cand
    body = format_cold_email_body(text, sender_name=sender_name)
    return subj, body


def generate_cold_email(
    config: AppConfig,
    company_name: str,
    role: str,
    raw_context: str = "",
    log_fn=print,
) -> tuple[str, str]:
    """Generate a personalized cold email (subject, body) grounded in AGENTS.md + resume projects."""
    p = config.profile
    sender_email = p.email or config.smtp_email
    clean_role = normalize_target_role(role, config)
    ctx = dict(
        company_name=company_name,
        role=clean_role,
        sender_name=p.sender_name,
        sender_title=p.sender_title,
        skills=p.skills,
        phone=p.phone,
        sender_email=sender_email,
        domain_hook=tailor_domain_hook(company_name, f"{clean_role} {raw_context}"),
        portfolio_url=p.portfolio_url,
        linkedin_profile_url=p.linkedin_profile_url,
    )
    fallback_subj = _fallback_subject(company_name, clean_role, p.sender_name)
    use_ai = getattr(config.email, "use_ai_personalization", True)
    has_llm = bool(config.gemini_api_key or config.openai_api_key or config.perplexity_api_key)

    if use_ai and has_llm:
        agents_ctx = load_agents_context(config)
        prompt = _build_email_prompt(agents_ctx, company_name, clean_role, raw_context, sender_name=p.sender_name)
        raw = _call_llm(config, prompt, log_fn=log_fn)
        if raw:
            ai_subj, body_core = parse_llm_email_output(raw, sender_name=p.sender_name)
            if len(body_core.split()) >= 80:
                sig_lines = [
                    "Best regards,",
                    p.sender_name,
                    f"Email: {sender_email}" if sender_email else "",
                    f"Mobile: {p.phone}" if p.phone else "",
                    f"LinkedIn: {p.linkedin_profile_url}" if p.linkedin_profile_url else "",
                    f"GitHub: {p.portfolio_url}" if p.portfolio_url else "",
                ]
                signature = "\n".join(line for line in sig_lines if line)
                return (ai_subj or fallback_subj), f"{body_core}\n\n{signature}"

    return fallback_subj, render_template(config.email.body_template, **ctx)

