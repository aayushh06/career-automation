"""LinkedIn connections messenger (Playwright, persistent logged-in profile).

Safety rules baked in:
  * Never solves / waits out / bypasses a CAPTCHA or security checkpoint - stops immediately.
  * Persistent browser profile: you sign in once, daily runs reuse the session.
  * Random human-like delays, daily cap, per-profile deduplication in SQLite.
"""
from __future__ import annotations

import random
import re
import time

from .config import AppConfig, render_template, tailor_domain_hook
from .db import StateDB

FEED_URL = "https://www.linkedin.com/feed/"
CONNECTIONS_URL = "https://www.linkedin.com/mynetwork/invite-connect/connections/"
EDITOR_SEL = ('div.msg-form__contenteditable[contenteditable="true"], '
              'div[role="textbox"][aria-label*="Write a message"]')
SEND_SEL = "button.msg-form__send-button, form.msg-form button[type='submit']"
LOGGED_OUT_MARKERS = ("/login", "/uas/login", "authwall", "/signup", "/checkpoint/lg/login")
NAV_SEL = 'nav.global-nav, #global-nav, a[href*="/mynetwork"], input[placeholder*="Search"]'

COLLECT_JS = r"""
() => {
  const slugOf = h => ((h || '').match(/\/in\/([^\/?#]+)/) || [])[1];
  const isMsgBtn = b => {
    const href = (b.getAttribute('href') || '').toLowerCase();
    const text = (b.innerText || '').trim().toLowerCase();
    const aria = (b.getAttribute('aria-label') || '').trim().toLowerCase();
    return href.includes('/messaging/compose/')
      || text === 'message'
      || /^(message|send a? ?message)\b/.test(aria);
  };
  const out = [], seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/in/"]')) {
    const slug = (slugOf(a.href) || '').toLowerCase();
    if (!slug || seen.has(slug)) continue;
    let node = a, btn = null;
    for (let i = 0; i < 9 && node; i++) {
      node = node.parentElement;
      if (!node) break;
      const slugs = new Set([...node.querySelectorAll('a[href*="/in/"]')]
        .map(l => (slugOf(l.href) || '').toLowerCase()).filter(Boolean));
      if (slugs.size > 1) { node = null; break; }
      btn = [...node.querySelectorAll('button, a')].find(isMsgBtn);
      if (btn) break;
    }
    if (!btn || !node) continue;
    seen.add(slug);
    btn.setAttribute('data-ca-msg', slug);
    let rawText = '';
    for (const l of node.querySelectorAll('a[href*="/in/"]')) {
      const t = (l.innerText || '').trim();
      if (t.length > rawText.length) rawText = t;
    }
    const parts = rawText.split(/\n+/).map(s => s.trim()).filter(Boolean);
    out.push({
      slug,
      name: parts[0] || rawText,
      headline: parts.slice(1).join(' | ').slice(0, 140),
      compose_url: btn.href || ''
    });
  }
  return out;
}
"""


class SecurityGateError(RuntimeError):
    pass


# ------------------------------------------------------------------ helpers
def normalize_linkedin_url(href: str) -> str | None:
    m = re.search(r"/in/([^/?#]+)", href or "")
    return f"https://www.linkedin.com/in/{m.group(1).lower()}" if m else None


_NOISE = re.compile(r"(?i)member[\u2019']s name|status is (online|reachable|offline)|"
                    r"view .{0,60}?profile|\b1st\b|\u2022")
_TITLES = {"dr", "mr", "mrs", "ms", "prof", "er", "ca"}


def extract_names(raw_text: str) -> tuple[str, str]:
    """Returns (full_name, first_name) from a noisy LinkedIn name string."""
    lines = []
    for line in (raw_text or "").splitlines():
        line = re.sub(r"\s+", " ", _NOISE.sub("", line)).strip(" ,.-")
        if line:
            lines.append(line)
    full = lines[0] if lines else ""
    first = ""
    for tok in full.split():
        m = re.match(r"[^\W\d_]+", tok)
        if m and m.group(0).lower() not in _TITLES:
            first = m.group(0).title()
            break
    if len(first) < 2:
        first = "there"
    return full, first


def check_security_gate(page) -> None:
    url = page.url.lower()
    if "checkpoint/challenge" in url or "captcha" in url:
        raise SecurityGateError(
            "LinkedIn presented a security checkpoint/challenge. Stopping immediately for "
            "account safety - please review it in a normal browser, then try again later.")


CLOSE_SEL = ('button[aria-label*="Close your conversation"], button[aria-label*="Close your draft"], '
             '.msg-overlay-bubble-header__control--close-btn')


def _linkedin_frames(page) -> list:
    """Top-level page plus LinkedIn child iframes (the message overlay lives in one)."""
    frames = [page]
    try:
        frames += [f for f in page.frames
                   if f != page.main_frame and "linkedin.com" in (f.url or "")]
    except Exception:
        pass
    return frames


def close_all_chat_overlays(page) -> None:
    for _ in range(6):
        closed = False
        for target in _linkedin_frames(page):
            try:
                btn = target.locator(CLOSE_SEL).first
                if btn.count() and btn.is_visible():
                    btn.click(timeout=500)
                    page.wait_for_timeout(200)
                    closed = True
            except Exception:
                continue
        if not closed:
            return


def _wait_for_editor_in_frames(page, timeout_ms: int = 8000):
    waited = 0
    while waited <= timeout_ms:
        for target in _linkedin_frames(page):
            try:
                loc = target.locator(EDITOR_SEL).last
                if loc.count() > 0 and loc.is_visible():
                    return target, loc
            except Exception:
                continue
        page.wait_for_timeout(250)
        waited += 250
    raise TimeoutError("Message editor did not appear")


def _logged_in(page) -> bool:
    url = page.url.lower()
    if any(m in url for m in LOGGED_OUT_MARKERS):
        return False
    try:
        return page.locator(NAV_SEL).count() > 0
    except Exception:
        return False


def _launch(config: AppConfig, pw, headless: bool):
    profile = config.path(config.linkedin.profile_dir)
    profile.mkdir(parents=True, exist_ok=True)
    kwargs = {}
    if headless:
        kwargs["user_agent"] = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
    return pw.chromium.launch_persistent_context(
        str(profile), headless=headless, viewport={"width": 1366, "height": 860},
        args=["--disable-blink-features=AutomationControlled"], **kwargs)


def _wait_for_login(page, headless: bool, timeout_sec: int, log_fn) -> bool:
    page.goto(FEED_URL, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(1500)
    check_security_gate(page)
    if _logged_in(page):
        return True
    if headless:
        log_fn("Not logged in to LinkedIn. Run './run.sh login' once (visible browser) first.")
        return False
    log_fn(f"Please sign in to LinkedIn in the opened browser window (waiting up to "
           f"{timeout_sec // 60} minutes)...")
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        page.wait_for_timeout(2000)
        check_security_gate(page)
        if _logged_in(page):
            log_fn("Login detected - session saved for future runs.")
            return True
    log_fn("Timed out waiting for LinkedIn login.")
    return False


def ensure_linkedin_login(config: AppConfig, interactive_timeout_sec: int = 180, log_fn=print) -> bool:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        ctx = _launch(config, pw, headless=False)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            return _wait_for_login(page, False, interactive_timeout_sec, log_fn)
        except SecurityGateError as e:
            log_fn(str(e))
            return False
        finally:
            ctx.close()


# ------------------------------------------------------------------ sending
def _compose_and_send(target, page, text: str, resume_path=None) -> str:
    """Types into the chat editor living in `target` (Page or Frame). Returns 'sent'/'duplicate'."""
    editor = target.locator(EDITOR_SEL).last
    editor.wait_for(state="visible", timeout=8000)
    page.wait_for_timeout(1200)  # let thread history render
    snippet = text[:45].strip().lower()
    try:
        history = " ".join(target.locator("div.msg-s-event-listitem__body").all_inner_texts()).lower()
    except Exception:
        history = ""
    if snippet and snippet in re.sub(r"\s+", " ", history):
        return "duplicate"
    if resume_path and resume_path.is_file():
        try:
            file_input = target.locator('input[type="file"]').first
            if file_input.count() > 0:
                file_input.set_input_files(str(resume_path))
                page.wait_for_timeout(1500)
        except Exception:
            pass
    editor.click()
    editor.fill(text)
    send_btn = target.locator(SEND_SEL).last
    page.wait_for_timeout(400)
    if send_btn.count() and not send_btn.is_enabled():
        editor.fill("")
        editor.press_sequentially(text, delay=15)
        page.wait_for_timeout(400)
    if send_btn.count() and send_btn.is_visible() and send_btn.is_enabled():
        send_btn.click()
    else:  # "Press Enter to send" mode
        editor.press("Enter")
    page.wait_for_timeout(1800)
    return "sent"


def _send_via_compose_tab(context, compose_url: str, text: str, resume_path=None) -> str:
    tab = context.new_page()
    try:
        tab.goto(compose_url.replace("&interop=msgOverlay", ""), wait_until="domcontentloaded",
                 timeout=30000)
        check_security_gate(tab)
        return _compose_and_send(tab, tab, text, resume_path)
    finally:
        tab.close()


def _send_via_profile_tab(context, profile_url: str, text: str, resume_path=None) -> str:
    tab = context.new_page()
    try:
        tab.goto(profile_url, wait_until="domcontentloaded", timeout=30000)
        check_security_gate(tab)
        btn = tab.locator('main button[aria-label*="Message"], main a[aria-label*="Message"], '
                          'main button:has-text("Message")').first
        btn.wait_for(state="visible", timeout=10000)
        btn.click()
        target, _ = _wait_for_editor_in_frames(tab, 8000)
        status = _compose_and_send(target, tab, text, resume_path)
        close_all_chat_overlays(tab)
        return status
    finally:
        tab.close()


def send_message_to_connection(page, slug: str, profile_url: str, compose_url: str,
                               text: str, resume_path=None) -> str:
    close_all_chat_overlays(page)
    # Attempt 1: inline overlay (editor may live inside a LinkedIn child iframe)
    try:
        btn = page.locator(f'[data-ca-msg="{slug}"]').first
        btn.scroll_into_view_if_needed(timeout=3000)
        btn.click(timeout=5000)
        target, _ = _wait_for_editor_in_frames(page, 7500)
        status = _compose_and_send(target, page, text, resume_path)
        close_all_chat_overlays(page)
        return status
    except SecurityGateError:
        raise
    except Exception:
        close_all_chat_overlays(page)
    # Attempt 2: standalone compose page
    if compose_url:
        try:
            return _send_via_compose_tab(page.context, compose_url, text, resume_path)
        except SecurityGateError:
            raise
        except Exception:
            pass
    # Attempt 3: profile page Message button
    return _send_via_profile_tab(page.context, profile_url, text, resume_path)


# ------------------------------------------------------------------ pipeline
def run_linkedin_pipeline(config: AppConfig, db: StateDB, count: int | None = None,
                          dry_run: bool = False, log_fn=print) -> dict:
    from playwright.sync_api import sync_playwright
    lc = config.linkedin
    result = {"sent": 0, "skipped": 0, "failed": 0, "error": None}
    requested = count if count is not None else lc.default_count
    remaining = max(0, lc.daily_limit - db.count_linkedin_sent_today())
    target = requested if dry_run else min(requested, remaining)
    if target <= 0:
        log_fn(f"LinkedIn daily limit ({lc.daily_limit}) already reached. Skipping.")
        return result
    if target < requested:
        log_fn(f"Capping LinkedIn messages to {target} (daily limit {lc.daily_limit}).")

    with sync_playwright() as pw:
        try:
            ctx = _launch(config, pw, lc.headless)
        except Exception as e:
            result["error"] = (f"Could not start browser (is another run using the same profile?): {e}")
            log_fn(result["error"])
            return result
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            if not _wait_for_login(page, lc.headless, 180, log_fn):
                result["error"] = "Not logged in to LinkedIn."
                return result
            page.goto(CONNECTIONS_URL, wait_until="domcontentloaded", timeout=30000)
            check_security_gate(page)
            try:
                page.wait_for_selector('a[href*="/in/"]', timeout=15000)
            except Exception:
                result["error"] = "Could not find any connections on the page (LinkedIn layout changed?)."
                log_fn(result["error"])
                return result

            resume = config.path(config.profile.resume_path)
            resume_path = resume if resume.is_file() else None
            seen: set[str] = set()
            sent = stagnant = consecutive_fail = 0
            while sent < target and stagnant < 8 and consecutive_fail < 3:
                check_security_gate(page)
                cards = page.evaluate(COLLECT_JS)
                new_found = False
                for card in cards:
                    if sent >= target or consecutive_fail >= 3:
                        break
                    url = normalize_linkedin_url("/in/" + card["slug"])
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    new_found = True
                    if db.is_profile_messaged(url):
                        result["skipped"] += 1
                        continue
                    full, first = extract_names(card["name"])
                    headline = card.get("headline", "")
                    m_comp = re.search(r"(?i)(?:at|@)\s+([A-Za-z0-9 &.\-]{2,40})", headline)
                    company_name = m_comp.group(1).strip(" .,-|") if m_comp else "your team"
                    msg = render_template(
                        lc.message_template, first_name=first, full_name=full,
                        company_name=company_name,
                        domain_hook=tailor_domain_hook(company_name, headline),
                        sender_name=config.profile.sender_name,
                        sender_title=config.profile.sender_title,
                        skills=config.profile.skills,
                        phone=config.profile.phone,
                        linkedin_profile_url=config.profile.linkedin_profile_url,
                        portfolio_url=config.profile.portfolio_url)
                    if dry_run:
                        sent += 1
                        log_fn(f'[DRY-RUN LINKEDIN {sent}/{target}] {full} ({url}) -> "{msg[:80]}..."')
                        continue
                    try:
                        status = send_message_to_connection(page, card["slug"], url,
                                                            card.get("compose_url", ""), msg,
                                                            resume_path=resume_path)
                        consecutive_fail = 0
                    except SecurityGateError:
                        raise
                    except Exception as e:
                        consecutive_fail += 1
                        result["failed"] += 1
                        db.record_linkedin_message(url, "failed", full, first, card.get("headline"), message_text=msg,
                                                   error_msg=str(e)[:300])
                        log_fn(f"[LINKEDIN FAILED] {full}: {str(e)[:120]}")
                        close_all_chat_overlays(page)
                        continue
                    check_security_gate(page)
                    if status == "duplicate":
                        db.record_linkedin_message(url, "skipped_existing_chat", full, first, card.get("headline"))
                        result["skipped"] += 1
                        log_fn(f"[LINKEDIN SKIP] {full}: already messaged in thread history")
                        continue
                    db.record_linkedin_message(url, "sent", full, first, card.get("headline"), message_text=msg)
                    sent += 1
                    log_fn(f"[LINKEDIN SENT {sent}/{target}] {full} ({url})")
                    if sent < target:
                        page.wait_for_timeout(int(random.uniform(lc.min_delay_sec, lc.max_delay_sec) * 1000))
                if sent < target:
                    stagnant = 0 if new_found else stagnant + 1
                    try:
                        page.locator("[data-ca-msg]").last.scroll_into_view_if_needed(timeout=2000)
                    except Exception:
                        pass
                    page.evaluate("window.scrollBy(0, 1000)")
                    page.wait_for_timeout(2000)
            if sent == 0 and not seen:
                result["error"] = ("Loaded Connections page, but could not match any Message buttons "
                                   "(LinkedIn layout may have changed).")
                log_fn(result["error"])
            if consecutive_fail >= 3:
                result["error"] = "3 consecutive LinkedIn send failures - stopping (layout may have changed)."
                log_fn(result["error"])
            result["sent"] = sent
        except SecurityGateError as e:
            result["error"] = str(e)
            log_fn(result["error"])
        finally:
            ctx.close()
    return result
