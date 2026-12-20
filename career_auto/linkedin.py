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
from .personalizer import generate_linkedin_message

FEED_URL = "https://www.linkedin.com/feed/"
CONNECTIONS_URL = "https://www.linkedin.com/mynetwork/invite-connect/connections/"
EDITOR_SEL = ('div.msg-form__contenteditable[contenteditable="true"], '
              'div[role="textbox"][aria-label*="Write a message"]')
SEND_SEL = "button.msg-form__send-button, form.msg-form button[type='submit']"
LOGGED_OUT_MARKERS = ("/login", "/uas/login", "authwall", "/signup", "/checkpoint/lg/login")
NAV_SEL = 'nav.global-nav, #global-nav, a[href*="/mynetwork"], input[placeholder*="Search"]'

COLLECT_JS = r"""
() => {
  const EXCL = 'nav, header, aside, #global-nav, [class*="msg-overlay"], [data-test-msg-overlay], #interop-outlet, [role="dialog"]';
  const CARD_SEL = 'li, [role="listitem"], [data-view-name="people-search-result"], [data-view-name*="search-entity"], [data-chameleon-result-urn], .mn-connection-card, .reusable-search__result-container, .entity-result';
  const slugOf = h => ((h || '').match(/\/in\/([^\/?#]+)/) || [])[1];
  const isMsgBtn = b => {
    const href = (b.getAttribute('href') || '').toLowerCase();
    const text = (b.innerText || '').trim().toLowerCase();
    const aria = (b.getAttribute('aria-label') || '').trim().toLowerCase();
    return href.includes('/messaging/compose/')
      || text === 'message'
      || /^(message|send a? ?message)\b/.test(aria);
  };
  const CTA = /^(connect|follow|following|pending|invite\b.*connect)\b/i;
  const isCtaBtn = b => {
    if (isMsgBtn(b)) return true;
    const text = (b.innerText || '').trim();
    const aria = (b.getAttribute('aria-label') || '').trim();
    return CTA.test(text) || CTA.test(aria);
  };
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const msgBtnsIn = root => [...root.querySelectorAll('button, a')].filter(isMsgBtn);
  const ctaBtnsIn = root => [...root.querySelectorAll('button, a')].filter(isCtaBtn);
  const NOISE = /^(?:[\u2022\u00b7].*|(?:1st|2nd|3rd)(?:\s+degree.*)?|message|connect|follow|following|pending|connected.*|status is .*|view .* (?:profile|graphic link)|member.s name.*|.*mutual connections?.*|see open roles)$/i;
  const TITLES = ['dr', 'mr', 'mrs', 'ms', 'miss', 'prof', 'er', 'ca', 'adv', 'shri', 'smt'];
  const firstWord = s => {
    const ws = (s || '').match(/\p{L}{2,}/gu) || [];
    return (ws.find(w => !TITLES.includes(w.toLowerCase())) || '').toLowerCase();
  };
  const cleanLines = text => (text || '').split(/\n+/)
    .map(s => s.replace(/view .{0,60}?(?:profile|graphic link)/i, '').replace(/member[\u2019']s name/i, '').trim())
    .filter(s => s && !NOISE.test(s));
  const out = [], seen = new Set();
  const btns = [...document.querySelectorAll('button, a')]
    .filter(b => !b.closest(EXCL) && isMsgBtn(b) && visible(b));
  for (const btn of btns) {
    let card = null, primarySlug = null, cur = btn.parentElement;
    for (let i = 0; i < 10 && cur && cur !== document.body && cur !== document.documentElement; i++) {
      if (msgBtnsIn(cur).length > 1) break;
      if (card && ctaBtnsIn(cur).length > 1) break;
      if (cur.querySelectorAll(CARD_SEL).length > 1) break;
      const firstInCur = [...cur.querySelectorAll('a[href*="/in/"]')].find(l => slugOf(l.href));
      if (firstInCur) {
        const s = slugOf(firstInCur.href).toLowerCase();
        if (primarySlug === null) primarySlug = s;
        else if (s !== primarySlug) break;
        card = cur;
        if (cur.matches && cur.matches(CARD_SEL)) break;
      }
      cur = cur.parentElement;
    }
    if (!card) continue;
    const links = [...card.querySelectorAll('a[href*="/in/"]')].filter(l => slugOf(l.href));
    if (!links.length) continue;
    let ariaName = '';
    const am = (btn.getAttribute('aria-label') || '').trim()
      .match(/^(?:send a? ?message(?: to)?|message)\s+(.+)$/i);
    if (am && !/^(button|link)$/i.test(am[1].trim())) ariaName = am[1].trim();
    const fwAria = firstWord(ariaName);
    let chosen = links[0];
    if (fwAria) {
      const hit = (l => ((l.innerText || '').toLowerCase().includes(fwAria)));
      if (!hit(links[0])) { const alt = links.find(hit); if (alt) chosen = alt; }
    }
    const slug = slugOf(chosen.href).toLowerCase();
    if (!slug || seen.has(slug)) continue;
    let rawText = '';
    for (const l of links) {
      if ((slugOf(l.href) || '').toLowerCase() !== slug) continue;
      const t = (l.innerText || '').trim();
      if (t.length > rawText.length) rawText = t;
    }
    const cleanParts = cleanLines(rawText);
    let spanName = '';
    for (const l of links) {
      if ((slugOf(l.href) || '').toLowerCase() !== slug) continue;
      for (const sp of l.querySelectorAll('span[aria-hidden="true"]')) {
        const t = (sp.innerText || '').trim();
        if (t && t.length <= 80 && !/\n/.test(t) && !NOISE.test(t)) { spanName = t; break; }
      }
      if (spanName) break;
    }
    const name = cleanParts[0] || spanName || ariaName || rawText;
    const fwName = firstWord(name);
    if (fwAria && fwName && fwAria !== fwName) continue;  // button belongs to someone else
    let headline = '';
    const sub = card.querySelector('.entity-result__primary-subtitle, [class*="primary-subtitle"], .mn-connection-card__occupation');
    if (sub && (sub.innerText || '').trim()) headline = sub.innerText.trim().slice(0, 140);
    if (!headline) headline = cleanParts[1] || '';
    if (!headline) {
      const lines = cleanLines(card.innerText || '');
      const nm = (name || '').toLowerCase();
      const hit = lines.find(s => s.toLowerCase() !== nm && !s.toLowerCase().includes(nm));
      if (hit) headline = hit;
    }
    headline = headline.slice(0, 140);
    seen.add(slug);
    btn.setAttribute('data-ca-msg', slug);
    out.push({ slug, name, headline, compose_url: btn.href || '' });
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


_NOISE = re.compile(r"(?i)member[\u2019']s name|status is (?:online|reachable|offline)|"
                    r"view .{0,60}?(?:profile|graphic link)|"
                    r"\((?:she/her|he/him|they/them)\)|"
                    r"\b(?:1st|2nd|3rd)(?:\s+degree(?:\s+connection)?)?\b|[\u2022\u00b7]")
_TITLES = {"dr", "mr", "mrs", "ms", "miss", "prof", "er", "ca", "adv", "shri", "smt", "capt", "col"}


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
        m = re.match(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)*", tok)
        if m and len(m.group(0)) >= 2 and m.group(0).lower() not in _TITLES:
            first = m.group(0).title()
            break
    if len(first) < 2:
        first = "there"
    return full, first


_NAME_CHARS = r"[A-Za-z0-9][A-Za-z0-9 &.\-']{1,38}"
_ROLE_WORDS = (r"founder|co-founder|cofounder|ceo|cto|coo|cfo|director|vp|president|chairman|partner|owner|"
               r"head|lead|manager|engineer|developer|architect|recruiter|talent|hr|associate|consultant|"
               r"analyst|specialist|intern|building")
_CO_AT = re.compile(r"@\s*(" + _NAME_CHARS + r")")
_CO_ROLE_AT = re.compile(r"(?i)\b(?:" + _ROLE_WORDS + r")\b[^@]{0,40}?\b(?:at|of)\s+@?(" + _NAME_CHARS + r")")
_CO_LEAD_COMMA = re.compile(
    r"(?i)\b(?:founder|co-founder|cofounder|ceo|cto|managing director)"
    r"(?:\s*(?:&|and)\s*(?:founder|co-founder|cofounder|ceo|cto|managing director))?\s*,\s*(" + _NAME_CHARS + r")")
_CO_SKIP_SEG = re.compile(r"(?i)^\s*(?:ex[-\s]|former\b|prev(?:iously)?\b|past\b)|mutual connection|"
                          r"see open roles|^\s*message\s*$|^\s*1st\s*$")
_CO_BAD = {"scale", "stealth", "stealth mode", "freelance", "self-employed", "open to work",
           "opportunities", "your profile", "solving"}


def _company_ok(name: str) -> bool:
    low = name.lower()
    if len(name) < 2 or low in _CO_BAD:
        return False
    return not low.startswith(("solving ", "building scalable", "building ai"))


def extract_company_from_headline(headline: str) -> str:
    """Best-effort current company from a LinkedIn headline; 'your team' when unsure."""
    for seg in re.split(r"[|\u2022\u30fb\u00b7\u2013\u2014\n]", headline or ""):
        if not seg.strip() or _CO_SKIP_SEG.search(seg):
            continue
        for rx in (_CO_AT, _CO_ROLE_AT, _CO_LEAD_COMMA):
            m = rx.search(seg)
            if not m:
                continue
            cand = m.group(1).strip(" .,-|'")
            if _company_ok(cand):
                return cand
    return "your team"


_TARGET_ROLE_RE = re.compile(
    r"(?i)\b(?:founder|co-founder|cofounder|ceo|cto|coo|cfo|vp|vice president|director|"
    r"head of|hr|human resources|talent acquisition|talent partner|recruiter|recruiting|"
    r"recruitment|staffing|people ops|people operations|hiring manager|managing partner|owner)\b"
)


def is_target_linkedin_recipient(headline: str, company_name: str,
                                 excluded_domains: list[str] | None = None) -> bool:
    """True only for Founders, HRs, Talent Acquisition, Recruiters, etc., and never excluded employers."""
    blob = f"{headline or ''} {company_name or ''}".lower()
    for dom in (excluded_domains or []):
        stem = (dom or "").lower().split(".", 1)[0].strip()
        if not stem:
            continue
        if re.search(r"\b" + re.escape(stem) + r"\b", blob):
            return False
        if stem == "tataconsultancyservices" and "tata consultancy" in blob:
            return False
    return bool(_TARGET_ROLE_RE.search(headline or ""))


def check_security_gate(page) -> None:
    url = page.url.lower()
    if "checkpoint/challenge" in url or "captcha" in url:
        raise SecurityGateError(
            "LinkedIn presented a security checkpoint/challenge. Stopping immediately for "
            "account safety - please review it in a normal browser, then try again later.")


CLOSE_SEL = ('button[aria-label*="Close your conversation"], button[aria-label*="Close your draft"], '
             'button[aria-label^="Close conversation"], '
             '.msg-overlay-bubble-header__control--close-btn, '
             '.msg-overlay-bubble-header__controls button:has(svg[data-test-icon="close-small"]), '
             '.msg-overlay-bubble-header button:has(svg[data-test-icon="close-small"]), '
             'aside[class*="msg-overlay"] header button[aria-label="Close"], '
             '[class*="msg-overlay-conversation-bubble"] header button[aria-label="Close"], '
             '[class*="msg-overlay-conversation-bubble"] button:has(svg[data-test-icon="close-small"])')
DISCARD_SEL = ('.artdeco-modal button:has-text("Discard"), [role="dialog"] button:has-text("Discard"), '
               '[role="alertdialog"] button:has-text("Discard")')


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
                    try:  # dirty drafts ask for confirmation before closing
                        disc = target.locator(DISCARD_SEL).first
                        if disc.count() and disc.is_visible():
                            disc.click(timeout=500)
                            page.wait_for_timeout(200)
                    except Exception:
                        pass
            except Exception:
                continue
        if not closed:
            return


# Inspects the conversation box around a chat editor: who is it addressed to?
# Called as el.evaluate(INSPECT_CHAT_JS, {token, sel, body}).
INSPECT_CHAT_JS = r"""
(el, arg) => {
  const sel = arg.sel, bodySel = arg.body;
  const BOXSEL = '.msg-overlay-conversation-bubble, [class*="msg-overlay-conversation-bubble"], .msg-convo-wrapper, .scaffold-layout__detail, [role="dialog"]';
  let box = el.closest(BOXSEL);
  if (box) {
    while (box.parentElement && box.parentElement.matches && box.parentElement.matches(BOXSEL)
           && box.parentElement.querySelectorAll(sel).length <= 1) box = box.parentElement;
  } else {
    box = el;
    let cur = el.parentElement;
    while (cur && cur !== document.body && cur.tagName !== 'MAIN' && cur.id !== 'msg-overlay') {
      if (cur.querySelectorAll(sel).length > 1) break;
      box = cur;
      cur = cur.parentElement;
    }
  }
  if (arg.token) {
    el.ownerDocument.querySelectorAll('[data-ca-active-box]').forEach(n => n.removeAttribute('data-ca-active-box'));
    box.setAttribute('data-ca-active-box', arg.token);
  }
  const slugs = [];
  for (const a of box.querySelectorAll('a[href*="/in/"]')) {
    if (a.closest(bodySel)) continue;
    const m = (a.getAttribute('href') || '').match(/\/in\/([^\/?#]+)/);
    if (m) slugs.push(m[1].toLowerCase());
  }
  const names = [];
  const NSEL = ['.msg-overlay-bubble-header__title', '[class*="msg-overlay-bubble-header"] h2',
    '[class*="bubble-header"] a[href*="/in/"]', '.msg-entity-lockup__entity-title',
    '.msg-thread__link-to-profile', '.msg-s-profile-card a[href*="/in/"]',
    '.msg-connections-typeahead__added-recipient', '.msg-connections-typeahead .artdeco-pill',
    'header h2', 'h2', '[class*="header"]'];
  for (const s of NSEL) {
    for (const n of box.querySelectorAll(s)) {
      const t = (n.innerText || n.textContent || '').trim().replace(/\s+/g, ' ');
      if (t && t.length <= 200) names.push(t);
    }
  }
  for (const n of box.querySelectorAll('[aria-label]')) {
    const l = n.getAttribute('aria-label') || '';
    if (/conversation with|draft with|message to/i.test(l)) names.push(l);
  }
  const messages = [...box.querySelectorAll(bodySel)].map(n => (n.innerText || '').trim()).filter(Boolean);
  return { slugs, names, messages };
}
"""

_UI_WORDS = {"close", "your", "conversation", "draft", "with", "write", "message", "to", "new", "open",
             "minimize", "status", "is", "online", "offline", "reachable", "active", "now", "mobile"}


def _name_words(s: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[^\W\d_]{2,}", s or "") if w.lower() not in _TITLES]


def _recipient_matches(info: dict, slug: str, full_name: str, first_name: str) -> bool:
    """True only if the open chat box is addressed to the person we intend to message."""
    from urllib.parse import unquote
    slug_low = unquote(slug or "").lower().strip()
    box_slugs = [unquote(s).lower() for s in (info.get("slugs") or [])]
    if slug_low and slug_low in box_slugs:
        return True
    blob_low = " | ".join(info.get("names") or []).lower()
    fn = (first_name or "").lower()
    if not fn or fn == "there":
        return False
    if not re.search(r"\b" + re.escape(fn) + r"\b", blob_low):
        return False
    words = _name_words(re.split(r"[,|(\u2013\u2014\-]", full_name or "")[0])
    present = [w for w in re.findall(r"[^\W\d_]{2,}", blob_low) if w not in _UI_WORDS]
    if len(words) >= 2 and any(w != fn for w in present):
        if not re.search(r"\b" + re.escape(words[-1]) + r"\b", blob_low):
            return False
    vanity = [s for s in box_slugs if not s.startswith("acoaa")]
    if vanity and slug_low not in box_slugs:
        if len(words) < 2 or sum(1 for w in words if re.search(r"\b" + re.escape(w) + r"\b", blob_low)) < 2:
            return False
    return True


def _inspect_editor(loc, token: str = "") -> dict:
    return loc.evaluate(INSPECT_CHAT_JS, {"token": token, "sel": EDITOR_SEL, "body": MSG_BODY_SEL})


def _wait_for_editor_in_frames(page, timeout_ms: int = 8000, expected_recipient=None):
    """Returns (frame, locator). Without expected_recipient: the last visible editor (legacy).
    With expected_recipient=(slug, full_name, first_name): the conversation box verified to be
    addressed to that person (returned locator is that box); raises TimeoutError otherwise."""
    waited = 0
    last_seen: list = []
    while waited <= timeout_ms:
        for target in _linkedin_frames(page):
            try:
                locs = target.locator(EDITOR_SEL)
                n = locs.count()
                if expected_recipient is None:
                    loc = locs.last
                    if n > 0 and loc.is_visible():
                        return target, loc
                    continue
                for i in range(n - 1, -1, -1):
                    loc = locs.nth(i)
                    if not loc.is_visible():
                        continue
                    info = _inspect_editor(loc)
                    if _recipient_matches(info, *expected_recipient):
                        token = "ca" + re.sub(r"[^a-z0-9]", "", (expected_recipient[0] or "x").lower()) \
                                + str(int(time.time() * 1000))
                        _inspect_editor(loc, token)
                        return target, target.locator(f'[data-ca-active-box="{token}"]').first
                    last_seen = (info.get("names") or [])[:2]
            except Exception:
                continue
        page.wait_for_timeout(250)
        waited += 250
    if expected_recipient is not None:
        raise TimeoutError(f"Verified chat editor for {expected_recipient[1]} did not appear "
                           f"(saw: {last_seen})")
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
MSG_BODY_SEL = ("div.msg-s-event-listitem__body, p.msg-s-event-listitem__body, "
                ".msg-s-event-listitem__message-bubble, [data-event-urn*='urn:li:msg_message'], "
                "li.msg-s-message-list__event .msg-s-event__content")


def _type_formatted_message(editor, text: str, delay: int = 5) -> None:
    """Type text into LinkedIn's contenteditable, preserving paragraph breaks via Shift+Enter."""
    if "\n" not in (text or ""):
        editor.fill(text)
        return
    lines = (text or "").splitlines()
    for idx, line in enumerate(lines):
        if line:
            editor.press_sequentially(line, delay=delay)
        if idx < len(lines) - 1:
            editor.press("Shift+Enter")


def _compose_and_send(target, page, text: str, resume_path=None,
                      skip_existing_chats: bool = True, box=None, expected_recipient=None) -> str:
    """Types into the chat editor living in `target` (Page or Frame) - or, when `box` is given,
    strictly inside that one conversation box. With expected_recipient the box is re-verified
    right before anything is typed. Returns 'sent', 'duplicate' or 'existing_chat'."""
    scope = box if box is not None else target
    editor = scope.locator(EDITOR_SEL).first if box is not None else scope.locator(EDITOR_SEL).last
    editor.wait_for(state="visible", timeout=8000)
    page.wait_for_timeout(1500)  # let thread history render
    try:
        loader = scope.locator(".artdeco-loader, .msg-s-message-list-loader").first
        if loader.count() and loader.is_visible():
            page.wait_for_timeout(2000)
    except Exception:
        pass
    if expected_recipient is not None:
        info = _inspect_editor(editor)
        if not _recipient_matches(info, *expected_recipient):
            raise RuntimeError(f"Recipient mismatch in open chat: expected {expected_recipient[1]}, "
                               f"saw {info.get('names')}")
    snippet = text[:45].strip().lower()
    try:
        existing = [t.strip() for t in scope.locator(MSG_BODY_SEL).all_inner_texts() if t and t.strip()]
    except Exception:
        existing = []
    if skip_existing_chats and existing:
        return "existing_chat"
    history = re.sub(r"\s+", " ", " ".join(existing).lower())
    if snippet and snippet in history:
        return "duplicate"
    if resume_path and resume_path.is_file():
        try:
            file_input = scope.locator('input[type="file"]').first
            if file_input.count() > 0:
                file_input.set_input_files(str(resume_path))
                page.wait_for_timeout(1500)
        except Exception:
            pass
    editor.click()
    _type_formatted_message(editor, text)
    send_btn = scope.locator(SEND_SEL).first if box is not None else scope.locator(SEND_SEL).last
    page.wait_for_timeout(400)
    if send_btn.count() and not send_btn.is_enabled():
        editor.fill("")
        _type_formatted_message(editor, text, delay=15)
        page.wait_for_timeout(400)
    if send_btn.count() and send_btn.is_visible() and send_btn.is_enabled():
        send_btn.click()
    else:  # "Press Enter to send" mode
        editor.press("Enter")
    page.wait_for_timeout(1800)
    return "sent"


def _strip_overlay_param(url: str) -> str:
    def repl(m):
        if m.group(2) == "&":
            return m.group(1) if m.group(1) == "&" else "?"
        return ""
    return re.sub(r"([?&])interop=msgOverlay(&|$)", repl, url or "")


def _send_via_compose_tab(context, compose_url: str, text: str, resume_path=None,
                          skip_existing_chats: bool = True, expected_recipient=None) -> str:
    tab = context.new_page()
    try:
        tab.goto(_strip_overlay_param(compose_url), wait_until="domcontentloaded", timeout=30000)
        check_security_gate(tab)
        if expected_recipient is None:
            return _compose_and_send(tab, tab, text, resume_path, skip_existing_chats)
        target, box = _wait_for_editor_in_frames(tab, 10000, expected_recipient)
        return _compose_and_send(target, tab, text, resume_path, skip_existing_chats,
                                 box=box, expected_recipient=expected_recipient)
    finally:
        tab.close()


_MSG_ARIA = re.compile(r"(?i)^(?:send a? ?message(?: to)?|message)\s+(.+)$")


def _pick_profile_message_button(tab, expected_recipient):
    generic = ('main button[aria-label*="Message"], main a[aria-label*="Message"], '
               'main button:has-text("Message")')
    tab.locator(generic).first.wait_for(state="visible", timeout=10000)
    fn = re.sub(r"[^A-Za-z]", "", (expected_recipient[2] if expected_recipient else "") or "")
    if fn and fn.lower() != "there":
        named = tab.locator(f'main button[aria-label*="Message {fn}" i], main a[aria-label*="Message {fn}" i]')
        if named.count():
            return named.first
    cands = tab.locator(generic)
    for i in range(min(cands.count(), 10)):
        c = cands.nth(i)
        try:
            label = (c.get_attribute("aria-label") or "").strip()
            m = _MSG_ARIA.match(label)
            if m and fn and fn.lower() != "there":
                words = re.findall(r"[^\W\d_]{2,}", m.group(1))
                if words and words[0].lower() != fn.lower():
                    continue  # someone else's "Message" button (e.g. People also viewed)
            if c.is_visible():
                return c
        except Exception:
            continue
    raise RuntimeError("No matching Message button on profile page")


def _send_via_profile_tab(context, profile_url: str, text: str, resume_path=None,
                          skip_existing_chats: bool = True, expected_recipient=None) -> str:
    tab = context.new_page()
    try:
        tab.goto(profile_url, wait_until="domcontentloaded", timeout=30000)
        check_security_gate(tab)
        btn = _pick_profile_message_button(tab, expected_recipient)
        btn.click()
        target, box = _wait_for_editor_in_frames(tab, 8000, expected_recipient)
        if expected_recipient is None:
            status = _compose_and_send(target, tab, text, resume_path, skip_existing_chats)
        else:
            status = _compose_and_send(target, tab, text, resume_path, skip_existing_chats,
                                       box=box, expected_recipient=expected_recipient)
        close_all_chat_overlays(tab)
        return status
    finally:
        tab.close()


def send_message_to_connection(page, slug: str, profile_url: str, compose_url: str,
                               text: str, resume_path=None, skip_existing_chats: bool = True,
                               full_name: str = "", first_name: str = "") -> str:
    expected = (slug, full_name, first_name) if (slug or full_name or first_name) else None
    close_all_chat_overlays(page)
    # Attempt 1: inline overlay (editor may live inside a LinkedIn child iframe)
    try:
        btn = page.locator(f'[data-ca-msg="{slug}"]').first
        btn.scroll_into_view_if_needed(timeout=3000)
        btn.click(timeout=5000)
        target, box = _wait_for_editor_in_frames(page, 7500, expected)
        if expected is None:
            status = _compose_and_send(target, page, text, resume_path, skip_existing_chats)
        else:
            status = _compose_and_send(target, page, text, resume_path, skip_existing_chats,
                                       box=box, expected_recipient=expected)
        close_all_chat_overlays(page)
        return status
    except SecurityGateError:
        raise
    except Exception:
        close_all_chat_overlays(page)
    # Attempt 2: standalone compose page
    if compose_url:
        try:
            return _send_via_compose_tab(page.context, compose_url, text, resume_path,
                                         skip_existing_chats, expected)
        except SecurityGateError:
            raise
        except Exception:
            pass
    # Attempt 3: profile page Message button
    return _send_via_profile_tab(page.context, profile_url, text, resume_path,
                                 skip_existing_chats, expected)


# ------------------------------------------------------------------ traversal helpers
SCROLL_TO_BOTTOM_JS = r"""
() => {
  window.scrollTo(0, Math.max(document.body.scrollHeight, document.documentElement.scrollHeight));
  for (const el of document.querySelectorAll('main, main *, [class*="scaffold"], [class*="scroll"]')) {
    if (el.closest('[class*="msg-overlay"], #interop-outlet')) continue;
    if (el.scrollHeight > el.clientHeight + 50) {
      const oy = getComputedStyle(el).overflowY;
      if (oy === 'auto' || oy === 'scroll') el.scrollTop = el.scrollHeight;
    }
  }
}
"""

COUNT_SLUGS_JS = r"""
() => {
  const s = new Set();
  for (const a of document.querySelectorAll('a[href*="/in/"]')) {
    if (a.closest('nav, header, aside, #global-nav, [class*="msg-overlay"], #interop-outlet')) continue;
    const m = (a.getAttribute('href') || '').match(/\/in\/([^\/?#]+)/);
    if (m) s.add(m[1].toLowerCase());
  }
  return s.size;
}
"""

LOAD_MORE_SEL = ('main button:has-text("Load more"), main button:has-text("Show more results"), '
                 'main button:has-text("Show more"), button.scaffold-finite-scroll__load-button')


def _click_load_more(page) -> bool:
    try:
        btn = page.locator(LOAD_MORE_SEL).first
        if btn.count() and btn.is_visible():
            btn.click(timeout=2000)
            return True
    except Exception:
        pass
    return False


def _scroll_connections_to_bottom_and_wait(page, wait_ms: int = 6000) -> bool:
    """Scroll to the very bottom of the Connections list and wait for new connections to load."""
    try:
        before = page.evaluate(COUNT_SLUGS_JS)
    except Exception:
        return False
    close_all_chat_overlays(page)
    _click_load_more(page)
    try:
        links = page.locator('main a[href*="/in/"], a[href*="/in/"]')
        if links.count() > 0:
            links.last.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        pass
    try:
        page.evaluate(SCROLL_TO_BOTTOM_JS)
        page.mouse.move(680, 520)
        page.mouse.wheel(0, 2200)
    except Exception:
        pass
    waited = 0
    while waited < wait_ms:
        page.wait_for_timeout(500)
        waited += 500
        try:
            if page.evaluate(COUNT_SLUGS_JS) > before:
                page.wait_for_timeout(600)  # let newly appended cards finish rendering
                return True
        except Exception:
            return False
        if waited in (1500, 3500):
            _click_load_more(page)
            try:
                page.evaluate(SCROLL_TO_BOTTOM_JS)
            except Exception:
                pass
    return False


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
        st = {"sent": 0, "fail": 0, "new": False}
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            if not _wait_for_login(page, lc.headless, 180, log_fn):
                result["error"] = "Not logged in to LinkedIn."
                return result

            resume = config.path(config.profile.resume_path)
            resume_path = resume if resume.is_file() else None
            seen: set[str] = set()

            def process_cards(cards) -> None:
                """Handle every card; stops early once target reached or too many failures."""
                for card in cards:
                    if st["sent"] >= target or st["fail"] >= 3:
                        return
                    url = normalize_linkedin_url("/in/" + card["slug"])
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    st["new"] = True
                    if db.is_profile_messaged(url):
                        result["skipped"] += 1
                        continue
                    full, first = extract_names(card["name"])
                    headline = card.get("headline", "")
                    company_name = extract_company_from_headline(headline)
                    if not is_target_linkedin_recipient(headline, company_name, config.search.excluded_domains):
                        result["skipped"] += 1
                        continue
                    msg = generate_linkedin_message(
                        config,
                        first_name=first,
                        full_name=full,
                        headline=headline,
                        company_name=company_name,
                        log_fn=log_fn,
                    )
                    if dry_run:
                        st["sent"] += 1
                        log_fn(f'[DRY-RUN LINKEDIN {st["sent"]}/{target}] {full} ({company_name}) ({url})\n{msg}\n')
                        continue
                    try:
                        status = send_message_to_connection(
                            page, card["slug"], url, card.get("compose_url", ""), msg,
                            resume_path=resume_path, skip_existing_chats=lc.skip_existing_chats,
                            full_name=full, first_name=first)
                    except SecurityGateError:
                        raise
                    except Exception as e:
                        st["fail"] += 1
                        result["failed"] += 1
                        db.record_linkedin_message(url, "failed", full, first, headline,
                                                   message_text=msg, error_msg=str(e)[:300])
                        log_fn(f"[LINKEDIN FAILED] {full}: {str(e)[:120]}")
                        close_all_chat_overlays(page)
                        continue
                    st["fail"] = 0
                    check_security_gate(page)
                    if status in ("duplicate", "existing_chat"):
                        db.record_linkedin_message(url, "skipped_existing_chat", full, first, headline)
                        result["skipped"] += 1
                        log_fn(f"[LINKEDIN SKIP] {full}: existing chat history")
                        page.wait_for_timeout(int(random.uniform(1.2, 2.5) * 1000))
                        continue
                    db.record_linkedin_message(url, "sent", full, first, headline, message_text=msg)
                    st["sent"] += 1
                    log_fn(f'[LINKEDIN SENT {st["sent"]}/{target}] {full} ({url})')
                    if st["sent"] < target:
                        page.wait_for_timeout(int(random.uniform(lc.min_delay_sec, lc.max_delay_sec) * 1000))

            # ---- Connections page loop: check loaded cards -> scroll to bottom -> wait -> repeat
            log_fn("  Opening Connections page (newest first, scrolling down as needed)...")
            page.goto(CONNECTIONS_URL, wait_until="domcontentloaded", timeout=30000)
            check_security_gate(page)
            try:
                page.wait_for_selector('a[href*="/in/"]', timeout=15000)
            except Exception:
                result["error"] = "Could not find any connections on the Connections page (LinkedIn layout changed?)."
                log_fn(result["error"])
            stagnant = 0
            scrolls = 0
            max_scrolls = max(500, lc.max_pages_per_run * 8)
            while not result["error"] and st["sent"] < target and st["fail"] < 3 and stagnant < 15 and scrolls < max_scrolls:
                check_security_gate(page)
                st["new"] = False
                before_seen = len(seen)
                cards = page.evaluate(COLLECT_JS)
                process_cards(cards)
                if st["sent"] >= target or st["fail"] >= 3:
                    break
                if len(seen) > before_seen and scrolls > 0 and scrolls % 3 == 0:
                    log_fn(f"  [Connections] scanned {len(seen)} profiles so far ({st['sent']}/{target} messaged) - scrolling for more...")
                grew = _scroll_connections_to_bottom_and_wait(page, wait_ms=6000)
                scrolls += 1
                stagnant = 0 if (st["new"] or grew) else stagnant + 1
            if not result["error"] and st["sent"] < target and st["fail"] < 3 and stagnant >= 15:
                log_fn(f"  Reached the bottom of your Connections list ({len(seen)} profiles scanned, {st['sent']}/{target} messaged).")

            if st["sent"] == 0 and not seen and not result["error"]:
                result["error"] = ("Loaded Connections page, but could not match any Message buttons "
                                   "(LinkedIn layout may have changed).")
                log_fn(result["error"])
            if st["fail"] >= 3:
                result["error"] = "3 consecutive LinkedIn send failures - stopping (layout may have changed)."
                log_fn(result["error"])
        except SecurityGateError as e:
            result["error"] = str(e)
            log_fn(result["error"])
        finally:
            result["sent"] = st["sent"]
            ctx.close()
    return result
