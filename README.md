# Career Automation

One click, every day:
1. **Hiring emailer** - finds companies that are hiring (HN "Who is hiring", Remotive, Arbeitnow, your own list), finds their careers page / HR email, and emails them your resume.
2. **LinkedIn messenger** - pages through your 1st-degree connections (all 2,000+, not just the first screen) and sends the same message to the next N people you have **never chatted with**. Anyone with an existing chat thread is skipped. A bookmark in the DB remembers where it stopped, so each day continues where the last run ended (default 20/day).

Everything is deduplicated in SQLite (`data/automation.db`), so every day picks up new companies and new connections. Daily caps and random delays keep your accounts safe.

## Setup (3 minutes)
1. Edit `config.yaml` - your name, title, links, roles, message templates, counts.
2. Put your resume at `./resume.pdf` (optional).
3. Edit `.env` (created on first run) - `SMTP_EMAIL` and a Gmail **App Password** (https://myaccount.google.com/apppasswords).
4. `./run.sh login` - sign in to LinkedIn once in the opened browser. The session is saved in `.browser_profile/`.
5. `./run.sh --dry-run` - preview exactly who would be emailed/messaged. Nothing is sent.
6. `./run.sh` - the real thing.

## Email queue (25/day)
Verified hiring emails are stored in a persistent queue in `data/automation.db`; each run sends up to `email.daily_limit` (25) and leaves the rest queued for tomorrow. The queue is refilled (~50 at a time) when it runs low, from:
- **Pasted lists** - paste ChatGPT's answer (table / numbered list / CSV / bare emails) into the box in `./run.sh ui`, or run `./run.sh import emails.txt` (or just `./run.sh import` and paste, then Ctrl+D).
- **AI web search** (optional) - set `GEMINI_API_KEY` (free at https://aistudio.google.com/apikey), `OPENAI_API_KEY` or `PERPLEXITY_API_KEY` in `.env`.
- Built-in sources: LinkedIn hiring posts, a curated list of Indian IT companies (crawled for HR emails), HN "Who is hiring", Remotive, Arbeitnow, Jobicy, and `custom_companies.txt` (lines containing an email are used directly).
Emails to `search.excluded_domains` (your employer, TCS) are never sent.

## Commands
| Command | What it does |
|---|---|
| `./run.sh` | Daily run (emails + LinkedIn) |
| `./run.sh --dry-run` | Preview only |
| `./run.sh --linkedin-count 20 --email-limit 10` | Override counts |
| `./run.sh --only-email` / `--only-linkedin` | Run one pipeline |
| `./run.sh ui` | Local control panel at http://127.0.0.1:8765 |
| `./run.sh status` | Today's quota, email queue, LinkedIn bookmark + recent activity |
| `./run.sh import [file]` | Add pasted/ChatGPT hiring emails to the send queue |
| `./run.sh install-shortcut` | Creates a desktop/app-menu icon that opens the panel |

## Notes
- Add target companies in `custom_companies.txt` (highest priority).
- Without `allow_generic_inbox`, `info@`/`contact@` addresses are ignored; only hiring/personal addresses are used.
- If LinkedIn shows a security checkpoint/CAPTCHA, the run stops immediately - handle it manually in a normal browser.
- Keep volumes modest (LinkedIn 10-25/day). LinkedIn's terms restrict automation; use at your own risk.
- Tests: `.venv/bin/python -m unittest discover -s tests -v`
