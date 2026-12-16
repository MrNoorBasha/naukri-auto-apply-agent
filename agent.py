"""
Naukri auto-apply agent.

Commands:
  python agent.py login            # one-time: log in manually in a real browser window
  python agent.py run              # DRY RUN (default): finds + filters jobs, clicks nothing
  python agent.py run --live       # actually clicks "Apply"
  python agent.py report           # show what was applied/skipped today

Design notes:
- You log in manually once. The session is saved in ./browser_profile, so the
  script never sees or stores your password and OTP/captcha are not a problem.
- Every job seen is stored in SQLite (jobs.db) so nothing is applied to twice.
- Jobs that need a questionnaire (chatbot) or an external company site are
  skipped and listed for manual follow-up.
"""
from __future__ import annotations

import argparse
import csv
import random
import re
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional, cast

import yaml
from playwright.sync_api import BrowserContext, Page, TimeoutError as PWTimeout, sync_playwright

BASE = Path(__file__).parent
PROFILE_DIR = BASE / "browser_profile"
DATABASES_DIR = BASE / "databases"
DB_PATH = BASE / "jobs.db"
SHOT_DIR = BASE / "screenshots"

# --- Selectors (Naukri changes these now and then; tweak here if needed) ---
SEL_CARD = "div.srp-jobtuple-wrapper, div.cust-job-tuple"
SEL_TITLE = "a.title"
SEL_COMPANY = "a.comp-name"
SEL_APPLY_BTN = "#apply-button, button.apply-button, button:has-text('Apply'):not(:has-text('company site'))"
SEL_COMPANY_SITE_BTN = "#company-site-button, button.company-site-button, button:has-text('Apply on company site')"
SEL_ALREADY = (
    "#already-applied, .already-applied, [class*='already-applied'], "
    "button:has-text('Already Applied'), span:has-text('Already Applied'), "
    "button:text-is('Applied'), span:text-is('Applied')"
)
SEL_CHATBOT = "[class*='chatbot_Drawer'], [class*='chatbot_Overlay']"
SEL_CHATBOT_SAVE = (
    "[class*='chatbot_Drawer'] .send:not(.disabled) .sendMsg, "
    "[class*='chatbot_Drawer'] button:has-text('Save'):not([disabled]), "
    "[class*='chatbot_Drawer'] button:has-text('Submit'):not([disabled]), "
    "[class*='chatbot_Drawer'] [class*='sendBtn']:not(.disabled)"
)
SEL_SUCCESS = "text=/successfully applied|application (has been )?sent|applied successfully/i"
SEL_MATCH_ITEM = "div[class*='MS__details']"


def load_config() -> dict[str, Any]:
    with open(BASE / "config.yaml", encoding="utf-8") as f:
        data = yaml.safe_load(f)
        return cast(dict[str, Any], data) if isinstance(data, dict) else {}


def init_db(con: sqlite3.Connection) -> None:
    con.execute(
        """CREATE TABLE IF NOT EXISTS jobs (
            url TEXT PRIMARY KEY, title TEXT, company TEXT,
            status TEXT, note TEXT, ts TEXT)"""
    )
    con.commit()


def get_daily_db_path(day_str: Optional[str] = None) -> Path:
    DATABASES_DIR.mkdir(parents=True, exist_ok=True)
    day = day_str or date.today().isoformat()
    return DATABASES_DIR / f"jobs-{day}.db"


def db(path: Optional[Path] = None) -> sqlite3.Connection:
    con = sqlite3.connect(path or DB_PATH)
    init_db(con)
    return con


def daily_db(day_str: Optional[str] = None) -> sqlite3.Connection:
    con = sqlite3.connect(get_daily_db_path(day_str))
    init_db(con)
    return con


def record(con: sqlite3.Connection, job: dict[str, str], status: str, note: str = "", extra_con: Optional[sqlite3.Connection] = None) -> None:
    ts_now = datetime.now().isoformat(timespec="seconds")
    con.execute(
        "INSERT OR REPLACE INTO jobs VALUES (?,?,?,?,?,?)",
        (job["url"], job["title"], job["company"], status, note, ts_now),
    )
    con.commit()
    if extra_con:
        extra_con.execute(
            "INSERT OR REPLACE INTO jobs VALUES (?,?,?,?,?,?)",
            (job["url"], job["title"], job["company"], status, note, ts_now),
        )
        extra_con.commit()


def applied_today(con: sqlite3.Connection) -> int:
    row = con.execute(
        "SELECT COUNT(*) FROM jobs WHERE status='applied' AND ts LIKE ?",
        (date.today().isoformat() + "%",),
    ).fetchone()
    return int(row[0]) if row else 0


def seen(con: sqlite3.Connection, url: str) -> bool:
    return con.execute(
        "SELECT 1 FROM jobs WHERE url=? AND status IN ('applied', 'already_applied', 'needs_manual')",
        (url,),
    ).fetchone() is not None


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def pause(cfg: dict[str, Any], lo: Optional[float] = None, hi: Optional[float] = None) -> None:
    lo = lo or float(cfg["delays"]["min_seconds"])
    hi = hi or float(cfg["delays"]["max_seconds"])
    time.sleep(random.uniform(lo, hi))


def blocked_page(page: Page) -> bool:
    # If standard job page elements are present, it is not blocked
    if page.locator("#apply-button, #company-site-button, #already-applied, h1[class*='title'], [class*='jd-header']").count() > 0:
        return False
    title = (page.title() or "").lower()
    if any(k in title for k in ("access denied", "unusual activity", "security check", "verify you are human", "challenge")):
        return True
    if page.locator("iframe[src*='captcha'], iframe[title*='reCAPTCHA'], #captcha, div.g-recaptcha, div.cf-turnstile").count() > 0:
        return True
    return False


def search_url(keyword: str, location: str, page_no: int, cfg: dict[str, Any]) -> str:
    path = f"{slug(keyword)}-jobs-in-{slug(location)}" if location else f"{slug(keyword)}-jobs"
    if page_no > 1:
        path += f"-{page_no}"
    s = cfg["search"]
    return (f"https://www.naukri.com/{path}?k={keyword.replace(' ', '%20')}"
            f"&experience={s['experience_years']}&jobAge={s['posted_within_days']}")


def collect_jobs(page: Page, cfg: dict[str, Any]) -> list[dict[str, str]]:
    jobs: list[dict[str, str]] = []
    for kw in cfg["search"]["keywords"]:
        for loc in cfg["search"]["locations"] or [""]:
            for n in range(1, cfg["search"]["max_pages"] + 1):
                page.goto(search_url(kw, loc, n, cfg), wait_until="domcontentloaded")
                if blocked_page(page):
                    print("!! Naukri is showing a captcha/block page. Stopping.")
                    return jobs
                try:
                    page.wait_for_selector(SEL_CARD, timeout=15000)
                except PWTimeout:
                    break  # no more results for this page
                for card in page.locator(SEL_CARD).all():
                    try:
                        a = card.locator(SEL_TITLE).first
                        comp = card.locator(SEL_COMPANY).first
                        url_attr = a.get_attribute("href")
                        if not url_attr:
                            continue
                        jobs.append({
                            "url": url_attr.split("?")[0],
                            "title": a.inner_text().strip(),
                            "company": comp.inner_text().strip() if comp.count() else "",
                        })
                    except Exception:
                        continue
                pause(cfg, 2, 5)
    # de-dupe, keep order
    uniq: dict[str, dict[str, str]] = {}
    for j in jobs:
        uniq.setdefault(j["url"], j)
    return list(uniq.values())


def passes_filters(job: dict[str, str], cfg: dict[str, Any]) -> Optional[str]:
    f = cfg["filters"]
    t, c = job["title"].lower(), job["company"].lower()
    if f["title_must_contain_any"] and not any(k.lower() in t for k in f["title_must_contain_any"]):
        return "title not matching"
    if any(k.lower() in t for k in f["title_must_not_contain"]):
        return "title excluded"
    if any(k.lower() in c for k in f["blocked_companies"]):
        return "company blocked"
    return None


def job_match_mismatch(page: Page) -> Optional[str]:
    """Return a mismatch reason if any Naukri 'Job match score' item is unmatched."""
    items = page.locator(SEL_MATCH_ITEM)
    if items.count() == 0:
        return None
    unmatched: list[str] = []
    for item in items.all():
        try:
            label = item.inner_text().strip()
            icon = item.locator("i").first
            cls = (icon.get_attribute("class") or "") if item.locator("i").count() else ""
            if "check_circle" not in cls or "cross" in cls.lower():
                unmatched.append(label or "unknown")
        except Exception:
            continue
    if unmatched:
        return f"job match score mismatch ({', '.join(unmatched)})"
    return None


def resolve_answer(q_text: str, option_texts: list[str], answers: dict[str, Any]) -> tuple[str, Optional[int]]:
    """
    Determines the best answer for a chatbot questionnaire prompt.
    Returns (answer_string, option_index_to_click).
    If an option matches, option_index_to_click is the index in option_texts;
    otherwise option_index_to_click is None and answer_string should be typed.
    """
    q = q_text.lower().strip()
    notice_val = str(answers.get("notice_period", "Immediate"))
    curr_ctc_val = str(answers.get("current_ctc", "6.24"))
    exp_ctc_val = str(answers.get("expected_ctc", "12"))
    exp_val = str(answers.get("total_experience", "4.5"))
    loc_val = str(answers.get("preferred_location", "Bengaluru"))
    offer_val = str(answers.get("holding_offer", "No"))
    ex_emp_val = str(answers.get("ex_employee", "NA"))
    relocate_val = str(answers.get("relocate", "Yes"))

    # Strip leading numbers like "1. ", "1) ", "A. " from options for clean matching
    opts_clean = [re.sub(r"^[0-9a-zA-Z]+[\.\)\-\:\s]+", "", opt.strip().lower()).strip() for opt in option_texts]

    def find_opt(keywords: list[str]) -> Optional[int]:
        for kw in keywords:
            # First try exact match on cleaned option
            for idx, opt in enumerate(opts_clean):
                if opt == kw:
                    return idx
            # Then try substring match on cleaned option or raw option
            for idx, opt in enumerate(opts_clean):
                if kw in opt or kw in option_texts[idx].lower():
                    return idx
        return None

    # 1. Ex-employee status (e.g. "Are you an ex-Infosys employee? If Yes: ID, If No: Mention NA")
    if any(k in q for k in ["ex-", "ex employee", "worked with", "previous employee", "employee id", "ex infosys", "ex-infosys"]):
        idx = find_opt(["no", "na", "never", "not an ex"])
        return (ex_emp_val, idx)

    # 2. Date of Birth (DOB)
    if any(k in q for k in ["dob", "date of birth", "birth"]):
        dob_val = str(answers.get("dob", "14/01/2000"))
        return (dob_val, None)

    # 3. Notice period / LWD / Last working day
    if any(k in q for k in ["notice", "lwd", "last working day", "how soon", "joining time", "serving notice", "notice period"]):
        idx = find_opt(["immediate", "0-15", "0 to 15", "15 days", "< 15", "less than 15", "1 month", "30 days", "any"])
        return (notice_val, idx)

    # 4. Holding offer / other offers in hand
    if any(k in q for k in ["holding", "offer in hand", "other offer", "counter offer", "existing offer"]):
        idx = find_opt(["no", "none"])
        return (offer_val, idx)

    # 5. Current CTC / Salary
    if any(k in q for k in ["current ctc", "present ctc", "current fixed", "current salary"]) or ("current" in q and any(k in q for k in ["ctc", "package", "salary", "inr", "lpa"])):
        idx = find_opt(["6 to", "6 -", "5 to 7", "6.24", "6-8", "6 to 8", "5-7"])
        return (curr_ctc_val, idx)

    # 6. Expected CTC / Salary
    if any(k in q for k in ["expected ctc", "expecting ctc", "expected salary", "expected package"]) or ("expected" in q and any(k in q for k in ["ctc", "package", "salary", "inr", "lpa"])):
        idx = find_opt(["10 to 12", "10-12", "10 to 15", "11 to", "12 to", "10+", "12", "10"])
        return (exp_ctc_val, idx)

    # 7. F2F / In-Person Interview Readiness (e.g. "Are you ready to F2F interview?")
    if any(k in q for k in ["f2f", "face to face", "in person", "in-person", "ready to f2f", "ready for f2f"]):
        yes_idx = find_opt(["yes", "ready", "willing", "agree", "1. yes", "1"])
        f2f_ans = str(answers.get("f2f_interview", "Yes, I am ready"))
        return (f2f_ans, yes_idx)

    # 8. Location / Relocation / Willing to relocate / Bengaluru / Work from Office / Shifts
    if any(k in q for k in ["relocate", "relocation", "willing to relocate", "residing in", "current location", "preferred location", "work location", "willing to travel", "base location", "shift", "shifts", "hybrid", "wfo", "tier 1", "tier 2"]):
        # Radio buttons often give options: 1. Yes, 2. No -> Always select Yes for relocation/in-office
        yes_idx = find_opt(["yes", "1. yes", "willing", "agree"])
        if yes_idx is not None:
            return (relocate_val, yes_idx)
        idx = find_opt(["bengaluru", "bangalore", "remote", "yes", "any"])
        return (loc_val, idx)

    # 9. Interview availability timing (e.g. "What time will you be available for Virtual Interview tomorrow?")
    if any(k in q for k in ["interview", "virtual interview", "available time", "slot"]):
        idx = find_opt(["10", "11", "12", "morning", "anytime", "yes"])
        return ("10:00 AM to 6:00 PM", idx)

    # 10. Total or skill experience (e.g. "How many years of experience do you have in...")
    if any(k in q for k in ["years of experience", "experience do you have", "total experience", "relevant experience", "hands on experience", "experience in"]):
        idx = find_opt(["4 to 6", "4-6", "3 to 5", "3-5", "4+", "4.5", "4 years", "above 3", "2 to 5"])
        if idx is None and opts_clean:
            # Pick a middle range or first non-skip option
            valid_opts = [i for i, o in enumerate(opts_clean) if "skip" not in o]
            idx = valid_opts[min(1, len(valid_opts) - 1)] if valid_opts else 0
        return (exp_val, idx)

    # 10. Generic Yes/No radio buttons
    if find_opt(["yes"]) is not None and find_opt(["no"]) is not None:
        return ("Yes", find_opt(["yes"]))

    # 11. Generic options fallback
    if opts_clean:
        # Prefer non-skip option if available
        non_skip = [i for i, o in enumerate(opts_clean) if "skip" not in o]
        if non_skip:
            return (option_texts[non_skip[0]], non_skip[0])
        return (option_texts[0], 0)

    # 12. Generic text input fallback
    if "year" in q or "month" in q:
        return (exp_val, None)
    if any(k in q for k in ["ctc", "salary"]):
        return (exp_ctc_val, None)
    return ("Yes", None)


def _first_visible(locator: Any) -> Any:
    """Return the first visible element in a Playwright locator, or None."""
    for i in range(locator.count()):
        try:
            item = locator.nth(i)
            if item.is_visible():
                return item
        except Exception:
            continue
    return None


def _fill_chatbot_dob(page: Page, answers: dict[str, Any], step: int, q_text: str) -> bool:
    """Fill Naukri's 3-field DD/MM/YYYY DOB widget when visible inside the chatbot drawer."""
    day_loc = _first_visible(page.locator("[class*='chatbot_Drawer'] input.dob__input.day"))
    month_loc = _first_visible(page.locator("[class*='chatbot_Drawer'] input.dob__input.month"))
    year_loc = _first_visible(page.locator("[class*='chatbot_Drawer'] input.dob__input.year"))
    if not (day_loc and month_loc and year_loc):
        return False
    dob_parts = re.findall(r"\d+", str(answers.get("dob", "14/01/2000")))
    dd, mm, yyyy = (dob_parts + ["14", "01", "2000"])[:3] if len(dob_parts) < 3 else dob_parts[:3]
    print(f"   [Chatbot Q{step+1}] '{q_text[:50]}...' -> DOB: {dd}/{mm}/{yyyy}")
    day_loc.fill(dd.zfill(2))
    month_loc.fill(mm.zfill(2))
    year_loc.fill(yyyy)
    page.wait_for_timeout(500)
    return True


def _select_chatbot_checkboxes(page: Page, cfg: dict[str, Any], step: int, q_text: str) -> bool:
    """Select matching multi-select checkboxes inside the chatbot drawer."""
    cb_loc = page.locator(
        "[class*='chatbot_Drawer'] label.mcc__label, "
        "[class*='chatbot_Drawer'] input[type='checkbox'] + label"
    )
    visible_cbs: list[tuple[Any, str]] = []
    seen_labels: set[str] = set()
    for i in range(cb_loc.count()):
        try:
            lbl = cb_loc.nth(i)
            if lbl.is_visible():
                txt = lbl.inner_text().strip()
                if txt and txt not in seen_labels:
                    seen_labels.add(txt)
                    visible_cbs.append((lbl, txt))
        except Exception:
            continue
    if not visible_cbs:
        return False

    raw_skills = cfg.get("answers", {}).get("skills", []) or []
    filter_kws = cfg.get("filters", {}).get("title_must_contain_any", []) or []
    skill_kws = [str(k).lower().strip() for k in [*raw_skills, *filter_kws] if str(k).strip()]

    chosen = [
        (lbl, txt) for lbl, txt in visible_cbs
        if "skip" not in txt.lower() and any(kw in txt.lower() for kw in skill_kws)
    ]
    if not chosen:
        non_skip = [(lbl, txt) for lbl, txt in visible_cbs if "skip" not in txt.lower()]
        chosen = non_skip[:1] if non_skip else visible_cbs[:1]

    for lbl, _ in chosen:
        lbl.click()
        page.wait_for_timeout(250)
    print(f"   [Chatbot Q{step+1}] '{q_text[:50]}...' -> Checked: {[t for _, t in chosen]}")
    page.wait_for_timeout(500)
    return True


def answer_chatbot_questionnaire(page: Page, job: dict[str, str], cfg: dict[str, Any], max_steps: int = 15) -> tuple[str, str]:
    """
    Interacts with the recruiter screening chatbot drawer, answering questions
    using configured user profile details.
    """
    answers = cfg.get("answers", {})
    drawer = page.locator("[class*='chatbot_Drawer'], [class*='chatbot_Overlay']")
    if not drawer.count() or not drawer.first.is_visible():
        return "applied", ""

    print(f"   [Chatbot] Questionnaire detected for {job['company']}. Answering questions automatically...")

    for step in range(max_steps):
        page.wait_for_timeout(1500)
        # Check if drawer already closed or success confirmed
        if not drawer.first.is_visible():
            return "applied", "completed questionnaire (drawer closed)"
        if page.locator(SEL_SUCCESS).count() or page.locator(SEL_ALREADY).count():
            return "applied", "completed questionnaire (application submitted)"

        # Read latest question text
        q_elements = page.locator(
            "[class*='chatbot_Drawer'] [class*='botItem'], "
            "[class*='chatbot_Drawer'] .botMsg, "
            "[class*='chatbot_Drawer'] [class*='msg-content'], "
            "[class*='chatbot_Drawer'] p, "
            "[class*='chatbot_Drawer'] [class*='question']"
        )
        q_text = ""
        count_q = q_elements.count()
        for i in range(count_q - 1, -1, -1):
            try:
                t = q_elements.nth(i).inner_text().strip()
                if t and len(t) > 5 and not t.lower().startswith("hi ") and not t.lower().startswith("thank you"):
                    q_text = t
                    break
            except Exception:
                continue

        # Look for individual selectable options, radio buttons, and chips
        # EXCLUDE chat history message bubbles (user responses and bot questions)
        opts_loc = page.locator(
            "[class*='chatbot_Drawer'] .chipsContainer [class*='Chip'], "
            "[class*='chatbot_Drawer'] .chatbot_Chips [class*='Chip'], "
            "[class*='chatbot_Drawer'] .chips [class*='Chip'], "
            "[class*='chatbot_Drawer'] .chipsWrap [class*='Chip'], "
            "[class*='chatbot_Drawer'] [role='radio'], "
            "[class*='chatbot_Drawer'] [role='option'], "
            "[class*='chatbot_Drawer'] input[type='radio'] + label, "
            "[class*='chatbot_Drawer'] input[type='radio'], "
            "[class*='chatbot_Drawer'] [class*='radioItem'], "
            "[class*='chatbot_Drawer'] [class*='optionItem']"
        )
        visible_opts = []
        for i in range(opts_loc.count()):
            try:
                opt = opts_loc.nth(i)
                if opt.is_visible():
                    t = opt.inner_text().strip()
                    # Only accept single distinct options (less than 60 chars)
                    if t and len(t) < 60 and not t.lower().startswith("hi "):
                        visible_opts.append((opt, t))
            except Exception:
                continue

        # Look for visible text/number/contenteditable input box
        input_loc = page.locator(
            "[class*='chatbot_Drawer'] [contenteditable='true'], "
            "[class*='chatbot_Drawer'] textarea, "
            "[class*='chatbot_Drawer'] input:not([type='radio']):not([type='checkbox']):not([type='file']):not([type='hidden']):not(.dob__input)"
        )
        visible_inp = _first_visible(input_loc)
        has_input = visible_inp is not None

        option_texts = [vo[1] for vo in visible_opts]
        ans_text, opt_idx = resolve_answer(q_text, option_texts, answers)

        # If option chosen is just 'Skip' but text input is available, prefer typing a real answer
        if opt_idx is not None and opt_idx < len(visible_opts) and has_input:
            chosen_opt_txt = visible_opts[opt_idx][1].lower()
            if "skip" in chosen_opt_txt:
                opt_idx = None

        answered = False
        has_dob_or_cb = False
        try:
            if _fill_chatbot_dob(page, answers, step, q_text):
                answered = True
                has_dob_or_cb = True
            elif _select_chatbot_checkboxes(page, cfg, step, q_text):
                answered = True
                has_dob_or_cb = True
        except Exception as e:
            print(f"   [Chatbot] Widget fill error: {e}")

        if not answered and opt_idx is not None and opt_idx < len(visible_opts):
            target_opt, chosen_text = visible_opts[opt_idx]
            print(f"   [Chatbot Q{step+1}] '{q_text[:50]}...' -> Selected: '{chosen_text}'")
            try:
                target_opt.click()
                page.wait_for_timeout(1000)
                answered = True
            except Exception as e:
                print(f"   [Chatbot] Option click error: {e}")
        elif not answered and visible_inp is not None:
            print(f"   [Chatbot Q{step+1}] '{q_text[:50]}...' -> Typed: '{ans_text}'")
            try:
                visible_inp.click()
                page.wait_for_timeout(300)
                # Clear any existing text if present
                page.keyboard.press("Meta+A" if "mac" in page.evaluate("navigator.platform").lower() else "Control+A")
                page.keyboard.press("Backspace")
                page.keyboard.type(ans_text, delay=35)
                page.wait_for_timeout(500)
                page.keyboard.press("Enter")
                page.wait_for_timeout(1000)
                answered = True
            except Exception as e:
                print(f"   [Chatbot] Input fill error: {e}")

        # Click Save / Submit button if visible and enabled (never match outer container divs)
        save_btn = _first_visible(page.locator(SEL_CHATBOT_SAVE))
        if save_btn is not None:
            try:
                save_btn.click()
                page.wait_for_timeout(2000)
            except Exception:
                pass

        # Check if submission is complete
        if not drawer.first.is_visible() or page.locator(SEL_SUCCESS).count() or page.locator(SEL_ALREADY).count():
            return "applied", "completed screening questionnaire"

        if not answered and not has_input and not visible_opts and not has_dob_or_cb:
            break

    # If drawer is still open after loop
    if drawer.first.is_visible():
        SHOT_DIR.mkdir(exist_ok=True)
        shot_path = SHOT_DIR / f"{slug(job['company'])}-unresolved-{int(time.time())}.png"
        page.screenshot(path=str(shot_path))
        return "needs_manual", f"questionnaire unresolved (screenshot: {shot_path.name})"

    return "applied", "completed screening questionnaire"


def try_apply(context: BrowserContext, job: dict[str, str], cfg: dict[str, Any], live: bool) -> tuple[str, str]:
    page = context.new_page()
    try:
        page.goto(job["url"], wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
        if blocked_page(page):
            return "blocked", "captcha/block page"
        if page.locator(SEL_ALREADY).count():
            return "already_applied", ""
        apply_btn = _first_visible(page.locator(SEL_APPLY_BTN))
        if apply_btn is None:
            if page.locator(SEL_COMPANY_SITE_BTN).count():
                return "external", "apply on company site"
            return "skipped", "no apply button found"
        if cfg.get("filters", {}).get("require_full_job_match", True):
            mismatch = job_match_mismatch(page)
            if mismatch:
                return "skipped", mismatch
        if not live:
            return "would_apply", "dry run"
        pages_before = len(context.pages)
        apply_btn.click()
        # Poll up to 8s for either chatbot draw2er, confirmation, or a confirmation tab
        for _ in range(16):
            page.wait_for_timeout(500)
            if len(context.pages) > pages_before:
                new_page = context.pages[-1]
                try:
                    new_page.wait_for_load_state("domcontentloaded", timeout=3000)
                except Exception:
                    pass
                new_url = (new_page.url or "").lower()
                confirmed_tab = (
                    "myapply" in new_url
                    or new_page.locator(SEL_SUCCESS).count() > 0
                    or new_page.locator(SEL_ALREADY).count() > 0
                )
                if confirmed_tab:
                    try:
                        new_page.close()
                    except Exception:
                        pass
                    return "applied", "confirmed in new tab"
            if page.locator(SEL_CHATBOT).count() and page.locator(SEL_CHATBOT).first.is_visible():
                return answer_chatbot_questionnaire(page, job, cfg)
            if (
                page.locator(SEL_SUCCESS).count()
                or page.locator(SEL_ALREADY).count()
                or page.locator(".apply-message, .success-message, [class*='apply-message'], [class*='success-message']").count()
            ):
                return "applied", ""
        # Fallback: reload the job page to check if Naukri now shows Applied
        page.goto(job["url"], wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        if page.locator(SEL_ALREADY).count():
            return "applied", "confirmed after reload"
        return "unknown", "could not confirm success; check manually"
    except Exception as e:  # keep the run alive on any single-job failure
        return "error", str(e)[:200]
    finally:
        page.close()


def get_profile_dir(cfg: Optional[dict[str, Any]] = None, account: Optional[str] = None) -> Path:
    if account:
        safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", account)
        return BASE / f"browser_profile_{safe_name}"
    if cfg and "browser" in cfg and cfg["browser"].get("profile_dir"):
        p = Path(cfg["browser"]["profile_dir"]).expanduser()
        return p if p.is_absolute() else BASE / p
    return BASE / "browser_profile"


def get_browser_kwargs(cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if cfg and "browser" in cfg:
        channel = cfg["browser"].get("channel")
        if channel:
            kwargs["channel"] = channel
    if "channel" not in kwargs and Path("/Applications/Google Chrome.app").exists():
        kwargs["channel"] = "chrome"
    return kwargs


def is_logged_in(page: Page) -> bool:
    try:
        login_btn = page.locator(".nI-gNb-lg-rg__login, a:has-text('Login')")
        if login_btn.count() > 0 and login_btn.first.is_visible():
            return False
        if page.locator(".nI-gNb-drawer, a[href*='mnjuser/profile'], a[href*='profile']").count() > 0:
            return True
        url = page.url.lower()
        if "mnjuser" in url and "login" not in url:
            return True
        return False
    except Exception:
        return False


def ensure_logged_in(page: Page, cfg: dict[str, Any], account: Optional[str] = None) -> bool:
    print("Checking Naukri login state in Chrome...")
    page.goto("https://www.naukri.com", wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    if is_logged_in(page):
        print("Active Naukri session confirmed!")
        return True

    print("\n" + "=" * 60)
    print("CHROME IS NOT LOGGED IN YET.")
    print("Navigating to login page now (Chrome will stay open)...")
    print("=" * 60 + "\n")
    page.goto("https://www.naukri.com/nlogin/login", wait_until="domcontentloaded")
    page.wait_for_timeout(2500)

    email = account or cfg.get("account", {}).get("email", "")
    if email:
        try:
            page.wait_for_selector("#usernameField", timeout=5000)
            page.locator("#usernameField").fill(email)
            print(f"Pre-filled email: {email}")
        except Exception:
            pass

    print("\n" + "*" * 60)
    print("ACTION REQUIRED IN OPENED CHROME WINDOW:")
    print("1. Click 'Use OTP to Login' (or 'Sign in with Google')")
    print("2. Enter the OTP in Chrome")
    print("3. DO NOT close Chrome! The agent will detect your login automatically.")
    print("*" * 60 + "\n")
    print("Waiting for login to complete (up to 5 minutes)...")

    for _ in range(300):
        page.wait_for_timeout(1000)
        url = page.url.lower()
        if ("mnjuser" in url or "profile" in url) and "login" not in url:
            print("Login success detected! User profile loaded.")
            page.wait_for_timeout(3000)
            return True
        if is_logged_in(page):
            print("Login success detected!")
            page.wait_for_timeout(3000)
            return True

    print("Login waiting period timed out.")
    return False


def cmd_login(args: argparse.Namespace) -> None:
    cfg = load_config() if (BASE / "config.yaml").exists() else {}
    account = getattr(args, "account", None) or cfg.get("account", {}).get("email", "")
    browser_kwargs = get_browser_kwargs(cfg)
    profile_dir = get_profile_dir(cfg, account)
    profile_dir.mkdir(parents=True, exist_ok=True)
    channel_name = browser_kwargs.get("channel", "default chromium")
    account_label = f" (Account: {account})" if account else ""
    print(f"Launching Google Chrome (channel: {channel_name}){account_label} with profile at: {profile_dir}")
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(profile_dir),
            headless=False,
            **browser_kwargs,
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        success = ensure_logged_in(page, cfg, account)
        ctx.close()
    if success:
        print("Session saved to Chrome profile successfully.")
    else:
        print("Login was not completed.")


def cmd_run(args: argparse.Namespace) -> None:
    cfg = load_config()
    account = getattr(args, "account", None)
    browser_kwargs = get_browser_kwargs(cfg)
    profile_dir = get_profile_dir(cfg, account)
    master_con = db()
    today_con = daily_db()
    today_db_file = get_daily_db_path()
    cap = int(cfg["limits"]["max_applications_per_day"])
    done = applied_today(master_con)
    print(f"Master Database: {DB_PATH}")
    print(f"Daily Database:  {today_db_file}")
    if account:
        print(f"Account:         {account}")
    if args.live and done >= cap:
        print(f"Daily cap reached ({done}/{cap}). Nothing to do.")
        master_con.close()
        today_con.close()
        return
    cdp_url = cfg.get("browser", {}).get("cdp_url") if cfg else None
    with sync_playwright() as p:
        if cdp_url:
            print(f"Connecting to running Chrome instance via CDP at {cdp_url}...")
            browser = p.chromium.connect_over_cdp(cdp_url)
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        else:
            ctx = p.chromium.launch_persistent_context(
                str(profile_dir),
                headless=bool(cfg["browser"]["headless"]),
                viewport={"width": 1366, "height": 850},
                **browser_kwargs,
            )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if not ensure_logged_in(page, cfg, account):
            print("Cannot proceed without login. Exiting.")
            ctx.close()
            master_con.close()
            today_con.close()
            return
        jobs = collect_jobs(page, cfg)
        print(f"Found {len(jobs)} unique jobs. Mode: {'LIVE' if args.live else 'DRY RUN'}")
        for job in jobs:
            if args.live and done >= cap:
                print(f"Daily cap reached ({cap}).")
                break
            if seen(master_con, job["url"]):
                continue
            reason = passes_filters(job, cfg)
            if reason:
                record(master_con, job, "filtered", reason, extra_con=today_con)
                continue
            status, note = try_apply(ctx, job, cfg, args.live)
            print(f"[{status:15}] {job['title']} @ {job['company']} {('- ' + note) if note else ''}")
            if status == "would_apply":
                pass  # don't record dry-run results, so a live run still sees them
            else:
                record(master_con, job, status, note, extra_con=today_con)
            if status == "applied":
                done += 1
            if status == "blocked":
                print("Stopping: Naukri asked for verification. Open it manually, then re-run later.")
                break
            pause(cfg)
        ctx.close()
    applied_count = applied_today(master_con)
    print(f"Applied today: {applied_count}/{cap}")
    master_con.close()
    today_con.close()


def cmd_report(args: argparse.Namespace) -> None:
    day = getattr(args, "date", None) or date.today().isoformat()
    day_db_path = get_daily_db_path(day)
    if day_db_path.exists():
        query_con = db(day_db_path)
        rows = query_con.execute(
            "SELECT ts,status,title,company,url,note FROM jobs ORDER BY ts DESC"
        ).fetchall()
        query_con.close()
    else:
        con = db()
        rows = con.execute(
            "SELECT ts,status,title,company,url,note FROM jobs WHERE ts LIKE ? ORDER BY ts DESC",
            (day + "%",)).fetchall()
        con.close()

    out = BASE / f"report-{day}.csv"
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time", "status", "title", "company", "url", "note"])
        w.writerows(rows)
    print(f"\n--- Job Report for {day} ({len(rows)} total records) ---")
    if day_db_path.exists():
        print(f"Daily Database:  {day_db_path}")
    for r in rows:
        note_str = f" - {r[5]}" if r[5] else ""
        print(f"[{r[1]:13}] {r[2]} @ {r[3]}{note_str}\n               {r[4]}")
    print(f"\nFull CSV report saved to: {out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Naukri auto-apply agent")
    sub = ap.add_subparsers(dest="cmd", required=True)

    login_p = sub.add_parser("login", help="Log in to Naukri in Google Chrome")
    login_p.add_argument("--account", "-a", type=str, default="", help="Account name or email for this login session")
    login_p.set_defaults(fn=cmd_login)

    r = sub.add_parser("run", help="Run the auto-apply agent")
    r.add_argument("--live", action="store_true", help="actually click Apply")
    r.add_argument("--account", "-a", type=str, default="", help="Account name or email to run with")
    r.set_defaults(fn=cmd_run)

    report_p = sub.add_parser("report", help="Generate daily CSV report")
    report_p.add_argument("--date", "-d", type=str, default="", help="Specific date for report (YYYY-MM-DD)")
    report_p.set_defaults(fn=cmd_report)

    a = ap.parse_args()
    a.fn(a)
