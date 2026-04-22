import asyncio
import hashlib
import json
import os
import re
import time
from collections import defaultdict

from dotenv import load_dotenv
load_dotenv()

from playwright.async_api import async_playwright
from openai import OpenAI
from imap_tools import MailBox, AND
import pdfplumber

client = OpenAI()

GMAIL_ADDRESS      = os.getenv("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")
RESUME_PATH        = os.getenv("BOT_RESUME_PATH", "resume.pdf")
job_url            = os.getenv("BOT_JOB_URL", "")

# Optional override: set WORKDAY_EMAIL in .env to use a different email than the resume
WORKDAY_EMAIL_OVERRIDE = os.getenv("WORKDAY_EMAIL", "").strip()
# Fallback emails to try if primary Workday account sign-in fails
WORKDAY_EMAIL_FALLBACKS = ["rishav.cog@gmail.com", "rishav.reff@gmail.com"]


# ── Resume / Profile ──────────────────────────────────────────────────────────

def extract_resume_text(path):
    text = ""
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            text += (page.extract_text() or "") + "\n"
    return text


def extract_profile_from_resume(text):
    prompt = f"""Extract the following fields from this resume.
Return ONLY a JSON object with these exact keys. If a field is not found, use empty string "".
Keys: first_name, last_name, email, phone, city, state, zip_code, address, linkedin, website, visa

Resume:
{text[:3000]}
"""
    res = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
    )
    data = json.loads(res.choices[0].message.content)
    return {
        "name":     f"{data.get('first_name','')} {data.get('last_name','')}".strip(),
        "first":    data.get("first_name", ""),
        "last":     data.get("last_name", ""),
        "email":    data.get("email", ""),
        "phone":    data.get("phone", ""),
        "city":     data.get("city", ""),
        "state":    data.get("state", ""),
        "zip":      data.get("zip_code", ""),
        "address":  data.get("address", ""),
        "linkedin": data.get("linkedin", ""),
        "website":  data.get("website", ""),
        "visa":     data.get("visa", "F1 OPT"),
        "resume_path": RESUME_PATH,
    }


print("Extracting profile from resume...")
resume_text  = extract_resume_text(RESUME_PATH)
user_profile = extract_profile_from_resume(resume_text)
print(f"  Name:  {user_profile['name']}")
print(f"  Email: {user_profile['email']}")
print(f"  Phone: {user_profile['phone']}")
print(f"  City:  {user_profile['city']}")

# Apply email override if set
if WORKDAY_EMAIL_OVERRIDE:
    user_profile["email"] = WORKDAY_EMAIL_OVERRIDE
    print(f"  [workday] Email override: {WORKDAY_EMAIL_OVERRIDE}")

# Deterministic password — same email always produces the same password across runs
# so Create Account and Sign In always agree, even across separate bot runs
def _make_wd_password(email: str) -> str:
    h = hashlib.sha256(email.lower().encode()).hexdigest()
    return f"Wd@{h[:4].capitalize()}{h[4:8].upper()}9!"  # 16 chars, meets all requirements

WD_PASSWORD = _make_wd_password(user_profile["email"])
print(f"  [workday] Account password: {WD_PASSWORD}")


# ── AI helpers ────────────────────────────────────────────────────────────────

def ask_ai(question, options=None):
    prompt = f"""You are filling a job application form.
RULES:
- Use ONLY the resume below
- Keep answers concise (1-3 sentences)
- For personal info not in resume, say "Not specified"
- For yes/no questions, infer from resume

QUESTION: {question}
"""
    if options:
        prompt += "\nOPTIONS (return the EXACT text of the best match, nothing else):\n"
        prompt += "\n".join(options)
    prompt += f"\n\nRESUME:\n{resume_text}"
    res = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
    )
    raw = res.choices[0].message.content.strip()
    # Take only first non-empty line — prevents multi-line responses confusing option matching
    first_line = next((l.strip() for l in raw.splitlines() if l.strip()), raw)
    return first_line.lstrip("-•* ").replace("**", "").replace("__", "").strip()


def ask_ai_checkboxes(question, options):
    prompt = f"""You are filling a job application form.
QUESTION: {question}
OPTIONS (select ALL that apply):
{chr(10).join(options)}

Return ONLY the exact text of options to select, one per line.
If uncertain, return: {options[-1]}

RESUME:
{resume_text}
"""
    res = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
    )
    lines = res.choices[0].message.content.strip().split("\n")
    return [l.lstrip("-•* ").replace("**", "").strip() for l in lines if l.strip()]


# ── Label extraction ──────────────────────────────────────────────────────────

async def get_label(page, el):
    try:
        fid = await el.get_attribute("id")
        if fid:
            lbl = await page.query_selector(f"label[for='{fid}']")
            if lbl:
                return (await lbl.inner_text()).strip()
        t = await el.evaluate("""el => {
            let node = el.parentElement;
            for (let i = 0; i < 10; i++) {
                if (!node) break;
                const lbl = node.querySelector('label, legend');
                if (lbl && lbl.innerText && lbl.innerText.trim())
                    return lbl.innerText.trim();
                node = node.parentElement;
            }
            return el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
        }""")
        return t.strip()
    except:
        return ""


# ── Dropdown option picker ────────────────────────────────────────────────────

async def pick_option(page, question):
    await page.wait_for_timeout(500)
    option_els = []
    for sel in ["[role='option']", "[role='listbox'] li", "[data-automation-id='promptOption']",
                ".select__option", "[class*='-option']"]:
        els = await page.query_selector_all(sel)
        vis = [e for e in els if await e.is_visible()]
        if vis:
            option_els = vis
            break

    if not option_els:
        await page.keyboard.press("Escape")
        return

    seen, options = set(), []
    for el in option_els:
        t = (await el.inner_text()).strip()
        # Skip "Select One" placeholder
        if t and t not in seen and len(t) < 300 and t.lower() not in ("select one", "select...", "-- none --"):
            seen.add(t)
            options.append((t, el))
    if not options:
        await page.keyboard.press("Escape")
        return

    texts = [o[0] for o in options]

    # Hardcoded answers for known fields — don't ask AI
    q_lower = question.lower()
    if any(x in q_lower for x in ["country phone code", "country code", "phone country"]):
        answer = "United States"
    elif any(x in q_lower for x in ["country", "nation"]) and "phone" not in q_lower:
        answer = "United States of America"
    else:
        answer = ask_ai(question, texts)
        # For required fields with no good AI match, strengthen the prompt
        if not answer or answer.lower() in ("not specified", "n/a") and "*" in question:
            answer = ask_ai(
                f"{question} (REQUIRED — pick the best option from the list)",
                texts
            )
    print(f"    AI: '{answer}'")

    chosen = None
    for text, el in options:
        if answer.lower().strip() == text.lower().strip():
            chosen = (text, el); break
    if not chosen:
        for text, el in options:
            if answer.lower() in text.lower() or text.lower() in answer.lower():
                chosen = (text, el); break
    if not chosen:
        print(f"    Fallback to first: '{options[0][0]}'")
        chosen = options[0]

    text, el = chosen
    # Try JS click first; if option disappears without value set, retry with keyboard
    await _js_click(page, el)
    await page.wait_for_timeout(300)
    # Verify the listbox closed (option selected successfully)
    still_open = await page.query_selector("[role='listbox']:not([style*='display: none'])")
    if still_open:
        # Listbox still open — try keyboard Enter on the option
        await el.focus()
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(200)
    print(f"    Selected: '{text}'")


# ── Gmail OTP (identical to bot.py) ──────────────────────────────────────────

def fetch_verification_code(since_time, timeout=120):
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        print("  [gmail] No credentials — skipping.")
        return None
    print(f"  [gmail] Polling inbox (up to {timeout}s)...")
    deadline = time.time() + timeout
    import datetime as _dt
    while time.time() < deadline:
        try:
            with MailBox("imap.gmail.com").login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD) as mb:
                msgs = list(mb.fetch(AND(date_gte=_dt.date.today()), mark_seen=False))
                print(f"  [gmail] {len(msgs)} email(s) today.")
                for msg in reversed(msgs):
                    msg_ts = msg.date.timestamp() if msg.date else since_time + 1
                    if msg_ts < since_time - 10:
                        continue
                    subject   = (msg.subject or "").lower()
                    raw_body  = msg.text or re.sub(r'<[^>]+>', ' ', msg.html or "")
                    keywords  = ["verify", "verification", "code", "confirm", "otp", "security"]
                    if not any(kw in subject or kw in raw_body.lower() for kw in keywords):
                        continue
                    ai_reply = client.chat.completions.create(
                        model="gpt-4o-mini",
                        messages=[
                            {"role": "system", "content": "Extract the verification/security code from this email. Reply with ONLY the code. If none, reply NONE."},
                            {"role": "user",   "content": f"Subject: {msg.subject}\n\n{raw_body[:1000]}"},
                        ],
                        max_tokens=20, temperature=0,
                    ).choices[0].message.content.strip()
                    if ai_reply and ai_reply.upper() != "NONE":
                        print(f"  [gmail] Code: {ai_reply}")
                        return ai_reply
        except Exception as e:
            print(f"  [gmail] Error: {e}")
        time.sleep(5)
    print("  [gmail] No code found within timeout.")
    return None


async def handle_verification(page, since_time):
    print("  [verification] Checking for security code field...")
    await page.wait_for_timeout(5000)

    single_char_inputs = await page.query_selector_all("input[maxlength='1']:not([type='hidden'])")
    visible_single = [el for el in single_char_inputs if await el.is_visible()]

    if len(visible_single) >= 4:
        print(f"  [gmail] {len(visible_single)}-box security code detected. Fetching from Gmail...")
        code = fetch_verification_code(since_time)
        if not code:
            print("  [gmail] No code retrieved — enter manually.")
            return
        print(f"  [gmail] Verification code: {code}")
        code = code[:len(visible_single)]
        for i, box in enumerate(visible_single[:len(code)]):
            await box.click()
            await box.fill(code[i])
            await page.wait_for_timeout(80)
        await page.wait_for_timeout(500)
        for sel in ["button[type='submit']", "button:has-text('Verify')", "button:has-text('Confirm')", "button:has-text('Submit')"]:
            btn = await page.query_selector(sel)
            if btn and await btn.is_visible():
                await btn.click()
                print("  [gmail] Code submitted.")
                break
        return

    # Single input fallback
    for sel in ["input[placeholder*='code' i]", "input[name*='code' i]",
                "input[type='text'][maxlength='6']", "input[type='text'][maxlength='8']"]:
        el = await page.query_selector(sel)
        if el and await el.is_visible():
            code = fetch_verification_code(since_time)
            if code:
                print(f"  [gmail] Verification code: {code}")
                await el.fill(code)
                await page.wait_for_timeout(500)
                for s2 in ["button[type='submit']", "button:has-text('Verify')"]:
                    b = await page.query_selector(s2)
                    if b and await b.is_visible():
                        await b.click()
            return

    print("  [verification] No verification field detected.")


# ── Workday-specific helpers ──────────────────────────────────────────────────

async def detect_section(page) -> str:
    """Return the name of the current Workday wizard section."""
    try:
        # ── 1. Widget presence (most reliable, check FIRST) ───────────────────
        pw = await page.query_selector('input[type="password"]')
        if pw and await pw.is_visible():
            return "account"
        if await page.query_selector('[data-automation-id="createAccountSubmitButton"]'):
            return "account"
        if await page.query_selector('[data-automation-id="signInSubmitButton"]'):
            return "account"
        if await page.query_selector('[data-automation-id="bottomNavigationSubmitButton"]'):
            return "review"
        if await page.query_selector('[data-automation-id="click_filter"][aria-label="Submit"]'):
            return "review"
        if await page.query_selector('input[type="file"], [data-automation-id*="fileUpload"]'):
            return "resume_upload"

        # ── 2. Active progress step label ─────────────────────────────────────
        for sel in [
            '[data-automation-id="progressStep--active"] [data-automation-id="progressStep--label"]',
            '[class*="progressStep"][class*="active"] span',
            '[aria-current="step"] span',
        ]:
            el = await page.query_selector(sel)
            if el:
                text = (await el.inner_text()).strip().lower()
                result = _classify_section(text)
                if result != "unknown":
                    return result

        # ── 3. Form-specific heading (avoid job title h2s) ────────────────────
        for sel in ['[data-automation-id="formHeader"] h2',
                    '[data-automation-id*="panel"] h2',
                    'main h2', 'form h2']:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                text = (await el.inner_text()).strip().lower()
                if text:
                    result = _classify_section(text)
                    if result != "unknown":
                        return result

        # ── 4. Any h2 that classifies cleanly ─────────────────────────────────
        for el in await page.query_selector_all('h2'):
            if await el.is_visible():
                text = (await el.inner_text()).strip().lower()
                result = _classify_section(text)
                if result != "unknown":
                    return result

        # ── 5. Page text contains "current step" pointing to review ───────────
        body_text = await page.evaluate("() => document.body.innerText")
        if "current step" in body_text and "review" in body_text.lower():
            # Extract current step name
            import re as _re
            m = _re.search(r'current step \d+ of \d+\s*\|?\s*(\w[\w ]*)', body_text, _re.IGNORECASE)
            if m:
                step_name = m.group(1).strip().lower()
                result = _classify_section(step_name)
                if result != "unknown":
                    return result

    except:
        pass
    return "unknown"


def _classify_section(text: str) -> str:
    if any(x in text for x in ["my information", "personal info", "contact"]):
        return "my_information"
    if any(x in text for x in ["my experience", "work experience", "education", "experience"]):
        return "my_experience"
    if any(x in text for x in ["application question", "screening", "additional question"]):
        return "questions"
    if any(x in text for x in ["self identify", "voluntary", "equal opportunity", "eeo", "diversity"]):
        return "self_identify"
    if any(x in text for x in ["review", "submit", "preview"]):
        return "review"
    if any(x in text for x in ["sign in", "create account", "log in", "account"]):
        return "account"
    if any(x in text for x in ["resume", "cv", "upload"]):
        return "resume_upload"
    return "unknown"


async def handle_apply_button(page):
    print("  [workday] Clicking Apply button...")
    for sel in [
        '[data-automation-id="jobPostingApplyButton"]',
        'a:has-text("Apply Now")',
        'button:has-text("Apply Now")',
        'a:has-text("Apply")',
        'button:has-text("Apply")',
    ]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await _js_click(page, btn)
            print("  [workday] Clicked Apply")
            await page.wait_for_timeout(3000)
            return True
    print("  [workday] No Apply button found — may already be on form")
    return False


async def dismiss_cookie_banner(page):
    """Dismiss any cookie consent banner."""
    await page.wait_for_timeout(1000)
    # Try text-based selectors
    for text in ["Accept Cookies", "Accept All Cookies", "Accept All", "Allow All",
                 "I Accept", "Allow Cookies", "OK", "Got it"]:
        try:
            btn = await page.query_selector(f'button:has-text("{text}")')
            if btn and await btn.is_visible():
                await btn.click()
                print(f"  [workday] Dismissed cookie banner: '{text}'")
                await page.wait_for_timeout(800)
                return
        except:
            continue
    # Fallback: find any button inside a cookie/consent container
    try:
        btn = await page.evaluate("""() => {
            const keywords = ['cookie', 'consent', 'gdpr', 'privacy-banner'];
            for (const kw of keywords) {
                const el = document.querySelector(`[id*="${kw}"] button, [class*="${kw}"] button`);
                if (el) { el.click(); return true; }
            }
            return false;
        }""")
        if btn:
            print("  [workday] Dismissed cookie banner via JS")
            await page.wait_for_timeout(800)
    except:
        pass


async def _js_click(page, el):
    """Click an element via JS mouse events — bypasses Playwright timeout and React overlays."""
    await page.evaluate("""el => {
        el.click();
        ['mousedown', 'mouseup', 'click'].forEach(type => {
            el.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true, view: window}));
        });
    }""", el)


async def _fill_input_robust(page, locator, value):
    """Fill a React-controlled input — clears via JS first to prevent doubling."""
    try:
        await locator.scroll_into_view_if_needed()
        await locator.click()
        await page.wait_for_timeout(100)
        # Clear existing value via JS before typing — more reliable than Control+a
        try:
            el = await locator.element_handle()
            await page.evaluate("""el => {
                const setter = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value').set;
                setter.call(el, '');
                el.dispatchEvent(new Event('input', {bubbles: true}));
            }""", el)
        except:
            await locator.press("Control+a")
            await locator.press("Delete")
        await page.wait_for_timeout(100)
        await locator.press_sequentially(value, delay=50)
        await page.wait_for_timeout(200)
        entered = await locator.input_value()
        if not entered:
            # Fallback: set via native setter if press_sequentially didn't register
            try:
                await page.evaluate("""([el, val]) => {
                    const setter = Object.getOwnPropertyDescriptor(
                        window.HTMLInputElement.prototype, 'value').set;
                    setter.call(el, val);
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }""", [el, value])
                await page.wait_for_timeout(200)
                entered = await locator.input_value()
            except:
                pass
        return entered
    except Exception as e:
        print(f"  [workday] ⚠ fill_input_robust error: {e}")
        return ""


async def _fill_email(page, email):
    """Fill an email field using atomic fill() — avoids browser autocomplete interference."""
    for sel in [
        '[data-automation-id="createAccountEmail"] input',
        '[data-automation-id="createAccountEmail"]',
        '[data-automation-id="email"] input',
        '[data-automation-id="email"]',
        'input[autocomplete="username"]',
        'input[autocomplete="email"]',
        'input[type="email"]',
    ]:
        loc = page.locator(sel).first
        if not (await loc.count() and await loc.is_visible()):
            continue
        # Disable autocomplete to prevent browser inserting saved credentials mid-type
        try:
            el_handle = await loc.element_handle()
            await page.evaluate("el => el.setAttribute('autocomplete','off')", el_handle)
        except:
            el_handle = None
        # Use JS click to bypass overlay/modal pointer-event interception
        try:
            if el_handle:
                await _js_click(page, el_handle)
            else:
                await loc.click(click_count=3, timeout=5000)
        except:
            pass
        await loc.fill(email)
        await page.wait_for_timeout(300)
        entered = await loc.input_value()
        print(f"  [workday] Email ({sel[:50]}): '{entered}'")
        if entered:
            return True
    # Last resort: first visible blank input that looks like an email field
    for inp in await page.query_selector_all('input:not([type="password"]):not([type="hidden"]):not([type="checkbox"])'):
        if not await inp.is_visible():
            continue
        val = (await inp.input_value()).strip()
        if val:
            continue
        lbl = await get_label(page, inp)
        if "email" not in lbl.lower() and "email" not in (await inp.get_attribute("placeholder") or "").lower():
            continue
        await inp.click()
        await inp.fill(email)
        await page.wait_for_timeout(200)
        entered = await inp.input_value()
        print(f"  [workday] Email (label-match '{lbl}'): '{entered}'")
        if entered:
            return True
    return False


async def _count_visible_pw(page) -> int:
    pw = page.locator('input[type="password"]')
    n = await pw.count()
    return sum([1 async for _ in _iter_visible(pw, n)])


async def _iter_visible(locator, count):
    for i in range(count):
        if await locator.nth(i).is_visible():
            yield i


async def handle_account_screen(page, email, password):
    print(f"  [workday] Account screen — email: {email} | password: {password}")

    await dismiss_cookie_banner(page)
    await page.wait_for_timeout(1000)

    # ── Try guest / no-account path first ────────────────────────────────────
    for sel in [
        'a:has-text("Apply Without Account")', 'button:has-text("Apply Without Account")',
        'a:has-text("Continue as Guest")',     'button:has-text("Continue as Guest")',
        'a:has-text("Apply as Guest")',        'button:has-text("Apply as Guest")',
    ]:
        el = await page.query_selector(sel)
        if el and await el.is_visible():
            await _js_click(page, el)
            print("  [workday] Chose guest / no-account path")
            await page.wait_for_timeout(2000)
            return

    vis_pw = await _count_visible_pw(page)

    # ── Detect which state we're in ───────────────────────────────────────────
    # Sign In page  → 1 visible password field
    # Create Acct   → 2 visible password fields (Password + Verify)
    # Pre-form page → 0 visible password fields (show both options)

    if vis_pw == 0:
        # Click "Create Account" link to open registration form
        for sel in [
            '[data-automation-id="click_filter"][aria-label="Create Account"]',
            '[aria-label="Create Account"]',
            '[data-automation-id="createAccount"]',
            'button:has-text("Create Account")',
            'a:has-text("Create Account")',
        ]:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                await _js_click(page, el)
                print(f"  [workday] Opened Create Account form ({sel})")
                try:
                    await page.wait_for_selector('input[type="password"]', state="visible", timeout=10000)
                except:
                    await page.wait_for_timeout(2000)
                vis_pw = await _count_visible_pw(page)
                break

    if vis_pw >= 2:
        # ── Create Account form ───────────────────────────────────────────────
        print("  [workday] Filling Create Account form...")
        await _fill_email(page, email)

        pw_loc = page.locator('input[type="password"]')
        for i in range(await pw_loc.count()):
            pw = pw_loc.nth(i)
            if not await pw.is_visible():
                continue
            entered = await _fill_input_robust(page, pw, password)
            print(f"  [workday] Password field {i+1}: {'✅' if entered else '❌ FAILED'}")

        # Terms checkbox
        for cb in await page.query_selector_all('input[type="checkbox"]'):
            try:
                if await cb.is_visible() and not await cb.is_checked():
                    lbl = await cb.evaluate("""el => {
                        const id=el.id;
                        if(id){const l=document.querySelector('label[for="'+id+'"]');if(l)return l.innerText.trim();}
                        const w=el.closest('label')||el.parentElement;
                        return w?w.innerText.trim():'';
                    }""")
                    if any(kw in lbl.lower() for kw in ["agree","terms","privacy","accept","acknowledge","consent"]):
                        await cb.check()
                        print(f"  [workday] Checked terms: {lbl[:60]}")
            except:
                continue

        # Submit Create Account — use query_selector_all to skip hidden click_filter links
        for sel in [
            '[data-automation-id="click_filter"][aria-label="Create Account"]',
            '[data-automation-id="createAccountSubmitButton"]',
            '[aria-label="Create Account"][role="button"]',
            'button[type="submit"]:has-text("Create")',
            'button[type="submit"]',
        ]:
            for btn in await page.query_selector_all(sel):
                if await btn.is_visible():
                    await _js_click(page, btn)
                    print(f"  [workday] Create Account submitted ({sel})")
                    await page.wait_for_timeout(4000)
                    # Check if we landed on blank/broken page after create account
                    # (happens when account already exists or email verification required)
                    body_text = (await page.evaluate("() => document.body.innerText")).strip()
                    has_form = await page.query_selector('input[type="password"], input[type="email"], [data-automation-id="bottomNavigationNextButton"]')
                    if not has_form and len(body_text) < 200:
                        print("  [workday] ⚠ Blank page after Create Account — navigating back and trying Sign In")
                        await page.goto(job_url)
                        await page.wait_for_timeout(2000)
                        await dismiss_cookie_banner(page)
                        await handle_apply_button(page)
                        await page.wait_for_timeout(2000)
                        # Try to click Sign In directly
                        for si_sel in ['[data-automation-id="click_filter"][aria-label="Sign In"]', 'a:has-text("Sign In")', 'button:has-text("Sign In")']:
                            si_btn = await page.query_selector(si_sel)
                            if si_btn and await si_btn.is_visible():
                                await _js_click(page, si_btn)
                                await page.wait_for_timeout(2000)
                                break
                    return

    else:
        # ── Sign In form (1 password field) ──────────────────────────────────
        print("  [workday] Filling Sign In form...")
        await _fill_email(page, email)

        pw_loc = page.locator('input[type="password"]')
        for i in range(await pw_loc.count()):
            pw = pw_loc.nth(i)
            if not await pw.is_visible():
                continue
            entered = await _fill_input_robust(page, pw, password)
            print(f"  [workday] Sign-in password: {'✅' if entered else '❌ FAILED'}")

        # Submit Sign In — use query_selector_all to find visible button
        for sel in [
            '[data-automation-id="click_filter"][aria-label="Sign In"]',
            '[data-automation-id="signInSubmitButton"]',
            '[aria-label="Sign In"][role="button"]',
            'button[type="submit"]:has-text("Sign")',
            'button[type="submit"]',
        ]:
            for btn in await page.query_selector_all(sel):
                if await btn.is_visible():
                    await _js_click(page, btn)
                    print(f"  [workday] Sign In submitted ({sel})")
                    await page.wait_for_timeout(4000)
                    # Log any visible error messages immediately after sign-in attempt
                    for err_sel in ['[data-automation-id="errorMessage"]', '[role="alert"]', '[class*="error" i]']:
                        for err_el in await page.query_selector_all(err_sel):
                            if await err_el.is_visible():
                                err_txt = (await err_el.inner_text()).strip()
                                if err_txt and len(err_txt) < 200:
                                    print(f"  [workday] Sign-in msg: {err_txt[:120]}")
                    # Check if sign-in failed (page shows logged-out state)
                    sign_in_btn = await page.query_selector('[data-automation-id="utilityButtonSignIn"]')
                    if sign_in_btn and await sign_in_btn.is_visible():
                        print("  [workday] ⚠ Sign In failed — checking for errors")
                        for err_sel in ['[data-automation-id="errorMessage"]', '[role="alert"]', '[class*="error"]']:
                            for err_el in await page.query_selector_all(err_sel):
                                if await err_el.is_visible():
                                    err_txt = (await err_el.inner_text()).strip()
                                    if err_txt:
                                        print(f"  [workday] ⚠ Sign-in error: {err_txt[:100]}")
                        # Try fallback email accounts
                        fallbacks = [e for e in WORKDAY_EMAIL_FALLBACKS if e != email]
                        if fallbacks:
                            new_email = fallbacks[0]
                            new_pw = _make_wd_password(new_email)
                            print(f"  [workday] Trying fallback account: {new_email}")
                            user_profile["email"] = new_email
                            # Navigate back and restart
                            await page.goto(job_url)
                            await page.wait_for_timeout(2000)
                            await dismiss_cookie_banner(page)
                            await handle_apply_button(page)
                            await page.wait_for_timeout(1500)
                            await handle_account_screen(page, new_email, new_pw)
                            return
                        print("  [workday] ⚠ All fallback accounts exhausted")
                    return

    print("  [workday] ⚠ Could not complete account screen — check browser")


async def handle_resume_upload(page, resume_path):
    print("  [workday] Resume upload screen...")

    # Click "Autofill with Resume" if shown before upload
    for sel in ['button:has-text("Autofill with Resume")', 'button:has-text("Upload")',
                '[data-automation-id="autofillWithResume"]']:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await _js_click(page, btn)
            await page.wait_for_timeout(1000)
            break

    # Set file on hidden input directly
    file_inputs = await page.query_selector_all('input[type="file"]')
    uploaded = False
    for fi in file_inputs:
        try:
            await fi.set_input_files(resume_path)
            print("  [workday] Resume uploaded")
            uploaded = True
            await page.wait_for_timeout(5000)  # wait for parsing spinner
            break
        except:
            continue

    if not uploaded:
        print("  [workday] ⚠ Could not upload resume — check browser")

    # Accept parsed data / click Continue
    await page.wait_for_timeout(2000)
    for sel in [
        'button:has-text("Use Parsed Data")',
        'button:has-text("Continue")',
        '[data-automation-id="bottomNavigationNextButton"]',
        'button:has-text("Next")',
    ]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await _js_click(page, btn)
            print("  [workday] Accepted parsed data / clicked Continue")
            await page.wait_for_timeout(2000)
            return
    print("  [workday] ⚠ No Continue button after upload — check browser")


async def handle_field_errors(page):
    """After clicking Next, read all error messages, ask AI what they mean, then re-fill."""
    # Collect all visible error messages
    error_msgs = []
    for sel in [
        '[data-automation-id="errorMessage"]',
        '[class*="errorMessage"]',
        '[class*="validationMessage"]',
        '[role="alert"]',
    ]:
        for el in await page.query_selector_all(sel):
            if await el.is_visible():
                txt = (await el.inner_text()).strip()
                if txt and txt not in error_msgs:
                    error_msgs.append(txt)

    if not error_msgs:
        return

    print(f"\n  [workday] ⚠ Errors after Next:")
    for e in error_msgs:
        print(f"    • {e}")

    # Categorise errors — some need re-fill, others are "record already exists" (skip)
    skip_keywords = ["already exists", "already been added", "duplicate"]
    needs_refill = [e for e in error_msgs if not any(kw in e.lower() for kw in skip_keywords)]
    skip_errors  = [e for e in error_msgs if any(kw in e.lower() for kw in skip_keywords)]
    for e in skip_errors:
        print(f"  [workday] ℹ️  Skipping (record already exists): {e[:80]}")

    if needs_refill:
        errors_str = "\n".join(f"- {e}" for e in needs_refill)
        page_text = await page.evaluate("() => document.body.innerText")
        ai_advice = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{
                "role": "user",
                "content": (
                    f"A job application form returned these validation errors:\n{errors_str}\n\n"
                    f"Page content:\n{page_text[:3000]}\n\n"
                    "In 2-3 sentences: what fields need to be fixed and what values should they have?"
                )
            }],
        ).choices[0].message.content.strip()
        print(f"  [AI diagnosis] {ai_advice}")
        # Re-run fill passes to fix outstanding required fields
        await fill_radio_buttons(page)
        await fill_checkboxes(page)
        await fill_dropdowns(page)
        await fill_text_fields(page)


async def _wait_for_section_load(page, timeout_ms=12000):
    """Wait until Workday has loaded the next section — spinner gone + form content present."""
    # Wait for any loading spinners to disappear
    for spinner_sel in ['[data-automation-id="spinner"]', '[class*="spinner"]', '[class*="loading"]']:
        try:
            await page.wait_for_selector(spinner_sel, state="hidden", timeout=5000)
        except:
            pass
    # Wait until at least one form input or nav button is visible
    deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
    while asyncio.get_event_loop().time() < deadline:
        nav_btn = await page.query_selector(
            '[data-automation-id="bottomNavigationNextButton"], '
            '[data-automation-id="bottomNavigationSubmitButton"], '
            '[data-automation-id="click_filter"][aria-label="Next"]'
        )
        if nav_btn and await nav_btn.is_visible():
            return True
        # Also accept if any form input appeared (section is loading)
        any_input = await page.query_selector('input[type="text"]:not([type="hidden"]), [data-automation-id="selectWidget"]')
        if any_input and await any_input.is_visible():
            await page.wait_for_timeout(500)  # small extra settle
            return True
        await page.wait_for_timeout(500)
    return False


async def click_next(page) -> bool:
    await page.wait_for_timeout(500)
    # Scroll to bottom so fixed-position nav buttons are accessible
    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    await page.wait_for_timeout(300)
    for sel in [
        '[data-automation-id="bottomNavigationNextButton"]',
        '[data-automation-id="bottomNavigationSaveButton"]',
        '[data-automation-id="bottomNavigationSubmitButton"]',
        '[data-automation-id="click_filter"][aria-label="Next"]',
        '[data-automation-id="click_filter"][aria-label="Save and Continue"]',
        '[data-automation-id="click_filter"][aria-label="Submit"]',
        '[aria-label="Next"][role="button"]',
        '[aria-label="Save and Continue"][role="button"]',
        '[aria-label="Submit"][role="button"]',
        'button:has-text("Save and Continue")',
        'button:has-text("Next")',
        'button:has-text("Continue")',
        'button:has-text("Submit")',
    ]:
        for btn in await page.query_selector_all(sel):
            if await btn.is_visible():
                await _js_click(page, btn)
                print("  [workday] → Next")
                # Wait for Workday to load the next section (up to 15s)
                await page.wait_for_timeout(2000)
                await _wait_for_section_load(page, timeout_ms=13000)
                await handle_field_errors(page)
                return True
    # Debug: list all visible buttons and dump visible page text
    all_btns = await page.query_selector_all('[role="button"], button, [data-automation-id*="Button"], [data-automation-id*="button"]')
    visible_btns = []
    for b in all_btns:
        if await b.is_visible():
            txt = (await b.inner_text()).strip()[:50]
            aid = await b.get_attribute("data-automation-id") or ""
            lbl = await b.get_attribute("aria-label") or ""
            visible_btns.append(f"'{txt}' aid={aid} lbl={lbl}")
    print(f"  [workday] ⚠ No Next button found. Visible buttons: {visible_btns[:8]}")
    # Dump visible page text to help diagnose blank/error pages
    try:
        page_text = await page.evaluate("() => document.body.innerText")
        print(f"  [workday] ⚠ Page text (first 500 chars): {page_text[:500].replace(chr(10), ' | ')}")
    except:
        pass
    return False


async def fill_text_fields(page):
    """Fill text/email/tel inputs — known Workday IDs first, then label+AI."""
    # Known Workday automation-id → profile mapping
    DEFAULT_ZIP = "75034"

    # Check if phone/work entries already exist as Workday records (not inputs).
    # If they do, don't try to add new ones — Workday will throw "already exists" errors.
    phone_record_exists = bool(await page.query_selector(
        '[data-automation-id="phone-number-value"], '
        '[data-automation-id*="phoneDevice"] [data-automation-id="inlineEditIcon"], '
        '[aria-label*="phone" i][data-automation-id*="row"]'
    ))
    work_record_exists = bool(await page.query_selector(
        '[data-automation-id*="previousWorker"] [data-automation-id="inlineEditIcon"], '
        '[data-automation-id*="workExperience"] [data-automation-id="inlineEditIcon"]'
    ))

    known = {
        "legalName--firstName":           lambda: user_profile["first"],
        "legalName--lastName":            lambda: user_profile["last"],
        "preferredName--firstName":       lambda: user_profile["first"],
        "email":                          lambda: user_profile["email"],
        "addressSection--city":           lambda: user_profile["city"],
        "addressSection--postalCode":     lambda: user_profile["zip"] or DEFAULT_ZIP,
        "addressSection--addressLine1":   lambda: user_profile["address"] if user_profile["address"] and "not specified" not in user_profile["address"].lower() and len(user_profile["address"]) < 60 and any(c.isdigit() for c in user_profile["address"]) else "123 Main Street",
    }
    # Only add phone fields if no existing phone record
    if not phone_record_exists:
        _phone_digits = re.sub(r'[\D]', '', user_profile["phone"])
        known["phone-number"] = lambda: _phone_digits
        known["phone-number-value"] = lambda: _phone_digits

    for aid, val_fn in known.items():
        # Try as container wrapping an input, or as the input itself
        el = await page.query_selector(
            f'[data-automation-id="{aid}"] input:not([type="hidden"]), '
            f'input[data-automation-id="{aid}"]'
        )
        if not el:
            container = await page.query_selector(f'[data-automation-id="{aid}"]')
            if container:
                el = await container.query_selector('input:not([type="hidden"])')
        if not el or not await el.is_visible():
            continue
        # Skip if already has a value (except postal code and phone which we always overwrite)
        always_overwrite = {"addressSection--postalCode", "phone-number", "phone-number-value"}
        existing = (await el.input_value()).strip()
        if existing and aid not in always_overwrite:
            continue
        val = val_fn()
        if not val or val.lower() in ("not specified", ""):
            continue
        # Phone and postal code need robust fill to clear React-controlled state
        if aid in ("addressSection--postalCode", "phone-number", "phone-number-value",
                   "phone-number-value"):
            loc = page.locator(
                f'[data-automation-id="{aid}"] input:not([type="hidden"]), '
                f'input[data-automation-id="{aid}"]'
            ).first
            if await loc.count():
                await _fill_input_robust(page, loc, val)
        else:
            await el.fill(val)
        print(f"  [text] {aid} → {val[:50]}")
        await page.wait_for_timeout(50)

    # Generic pass for any remaining blank text/email/tel inputs
    for inp in await page.query_selector_all('input[type="text"], input[type="email"], input[type="tel"], textarea'):
        try:
            if not await inp.is_visible():
                continue
            if (await inp.input_value()).strip():
                continue  # already filled
            label = await get_label(page, inp)
            if not label:
                continue
            # Skip honeypot / bot-trap fields
            if any(trap in label.lower() for trap in ["robot", "do not", "honeypot", "bot trap", "leave blank"]):
                continue
            is_required = "*" in label
            q = label.lower().replace("*", "").strip()
            if "first" in q and "name" in q:
                val = user_profile["first"]
            elif "last" in q and "name" in q:
                val = user_profile["last"]
            elif "email" in q:
                val = user_profile["email"]
            elif ("phone" in q or "tel" in q) and "extension" not in q and "ext" not in q:
                val = re.sub(r'[\D]', '', user_profile["phone"])
            elif "city" in q:
                val = user_profile["city"]
            elif "zip" in q or "postal" in q:
                val = user_profile["zip"] or "75034"
            elif "address" in q and "line" in q:
                val = user_profile["address"] if user_profile["address"] and any(c.isdigit() for c in user_profile["address"]) else "123 Main Street"
            elif "linkedin" in q:
                val = user_profile.get("linkedin", "") or ask_ai(label)
            elif "website" in q or "portfolio" in q:
                val = user_profile.get("website", "") or ask_ai(label)
            else:
                val = ask_ai(label)
            # For required fields: if AI returned nothing useful, ask AI with stronger instruction
            if is_required and (not val or val.lower() in ("not specified", "n/a", "")):
                val = ask_ai(
                    f"{label} (this field is REQUIRED — provide a reasonable answer based on the resume, "
                    f"or a sensible placeholder if not available)"
                )
            if val and val.lower() not in ("not specified", "n/a", ""):
                print(f"  [text] {label[:55]} → {val[:50]}")
                await inp.fill(val)
                await page.wait_for_timeout(50)
        except:
            continue


async def fill_dropdowns(page):
    """Handle Workday select widgets, comboboxes, and native <select> elements."""
    seen_q = set()
    # Skip phone-related dropdowns (country code etc.) if phone data already exists
    phone_exists = bool(await page.query_selector(
        '[data-automation-id="phone-number-value"], '
        '[data-automation-id*="phoneDevice"] [data-automation-id="inlineEditIcon"]'
    ))

    # ── 1. Native <select> elements ──────────────────────────────────────────
    for sel_el in await page.query_selector_all('select'):
        try:
            if not await sel_el.is_visible():
                continue
            question = await get_label(page, sel_el)
            if not question:
                question = await sel_el.get_attribute("aria-label") or ""
            if not question:
                continue
            q_key = question.lower()[:70]
            if q_key in seen_q:
                continue
            seen_q.add(q_key)
            # Get all non-placeholder options
            options = await sel_el.evaluate("""el => Array.from(el.options)
                .filter(o => o.text.trim() && o.text.toLowerCase() !== 'select one' && o.text.trim() !== '')
                .map(o => o.text.trim())
            """)
            if not options:
                continue
            print(f"\n  [select] {question[:65]}")
            answer = ask_ai(question, options)
            print(f"    AI: '{answer}'")
            # Find best matching option — default to FIRST option if no match
            chosen_text = None
            for opt in options:
                if answer.lower().strip() == opt.lower().strip():
                    chosen_text = opt; break
            if not chosen_text:
                for opt in options:
                    if answer.lower() in opt.lower() or opt.lower() in answer.lower():
                        chosen_text = opt; break
            if not chosen_text:
                chosen_text = options[0]  # always pick first if AI can't match
            await sel_el.select_option(label=chosen_text)
            print(f"    Selected: '{chosen_text}'")
            await page.wait_for_timeout(300)
        except Exception as e:
            print(f"  [select] error: {e}")
            continue

    # ── 2. Workday custom select widgets and comboboxes ──────────────────────
    triggers = await page.query_selector_all(
        '[data-automation-id="selectWidget"], '
        'button[aria-haspopup="listbox"], '
        '[role="combobox"], '
        '[data-automation-id*="dropdown"], '
        '[data-automation-id*="select"], '
        '[aria-haspopup="listbox"], '
        '[aria-haspopup="true"]'
    )
    # Debug: log what triggers were found
    vis_triggers = [t for t in triggers if await t.is_visible()]
    if vis_triggers:
        print(f"  [dropdown-debug] Found {len(vis_triggers)} visible dropdown triggers")
    for trigger in triggers:
        try:
            if not await trigger.is_visible():
                continue
            inner = (await trigger.inner_text()).strip()
            question = await get_label(page, trigger)
            if not question:
                continue
            is_req = "*" in question
            # Skip phone-related dropdowns if phone record already exists
            q_lower_check = question.lower()
            if phone_exists and any(x in q_lower_check for x in ["phone", "country code", "country phone"]):
                continue
            # Skip already-answered non-required dropdowns; always re-fill required ones
            if inner and inner.lower() not in ("select...", "select one", "-- none --", "", "choose...", "select"):
                if not is_req:
                    continue  # already answered and not required — leave it
            q_key = question.lower()[:70]
            if q_key in seen_q:
                continue
            seen_q.add(q_key)
            print(f"\n  [dropdown] {question[:65]}")
            await _js_click(page, trigger)
            await pick_option(page, question)
            await page.wait_for_timeout(200)
        except:
            continue


async def fill_checkboxes(page):
    """Handle single consent checkboxes and grouped checkbox questions."""
    all_cbs = await page.query_selector_all("input[type='checkbox']")
    groups: dict = defaultdict(list)
    for cb in all_cbs:
        try:
            name = (await cb.get_attribute("name") or "").strip()
            if not name:
                name = await cb.evaluate("""el => {
                    let p = el.parentElement;
                    for (let i=0;i<6;i++){
                        if(!p) break;
                        if(p.querySelectorAll('input[type="checkbox"]').length > 1)
                            return p.className+p.id;
                        p=p.parentElement;
                    }
                    return el.id||'single_'+Math.random();
                }""")
            groups[name].append(cb)
        except:
            continue

    seen_cb_q = set()
    for name, cbs in groups.items():
        try:
            if len(cbs) < 2:
                cb = cbs[0]
                label_text = await cb.evaluate("""el => {
                    const id=el.id;
                    if(id){const l=document.querySelector('label[for="'+id+'"]');if(l)return l.innerText.trim();}
                    const w=el.closest('label')||el.parentElement;
                    return w?w.innerText.trim():el.value||'';
                }""")
                consent_kw = ["acknowledge", "agree", "confirm", "consent", "policy",
                              "terms", "accept", "certify", "authorize", "privacy"]
                if any(kw in label_text.lower() for kw in consent_kw):
                    if not await cb.is_checked():
                        cb_id = await cb.get_attribute("id")
                        if cb_id:
                            lbl = await page.query_selector(f"label[for='{cb_id}']")
                            if lbl and await lbl.is_visible():
                                await lbl.click()
                            else:
                                await cb.click(force=True)
                        else:
                            await cb.click(force=True)
                        print(f"  [checkbox] Consent auto-checked: '{label_text[:60]}'")
                continue

            question = await cbs[0].evaluate("""el => {
                let node=el.parentElement;
                for(let i=0;i<10;i++){
                    if(!node) break;
                    const leg=node.querySelector('legend,h3,h4,[class*="label"]');
                    if(leg&&leg.innerText&&leg.innerText.trim()) return leg.innerText.trim();
                    node=node.parentElement;
                }
                return '';
            }""")
            if not question:
                continue
            q_key = question.lower()[:70]
            if q_key in seen_cb_q:
                continue
            seen_cb_q.add(q_key)

            cb_options = []
            for cb in cbs:
                cb_id = await cb.get_attribute("id")
                lbl_text = ""
                if cb_id:
                    lbl = await page.query_selector(f"label[for='{cb_id}']")
                    if lbl:
                        lbl_text = (await lbl.inner_text()).strip()
                if not lbl_text:
                    lbl_text = await cb.evaluate("el=>{const w=el.closest('label')||el.parentElement;return w?w.innerText.trim():el.value||'';}")
                if lbl_text:
                    cb_options.append((lbl_text, cb))

            if not cb_options:
                continue
            to_check = ask_ai_checkboxes(question, [o[0] for o in cb_options])
            print(f"  [checkbox group] {question[:55]}: {to_check}")
            for text, cb in cb_options:
                should = any(tc.lower().strip() in text.lower() or text.lower() in tc.lower().strip() for tc in to_check)
                if should and not await cb.is_checked():
                    cb_id = await cb.get_attribute("id")
                    if cb_id:
                        lbl = await page.query_selector(f"label[for='{cb_id}']")
                        if lbl and await lbl.is_visible():
                            await lbl.click()
                            await page.wait_for_timeout(80)
                            continue
                    await cb.click(force=True)
                    await page.wait_for_timeout(80)
        except:
            continue


async def fill_radio_buttons(page):
    """Handle radio button groups — uses AI to pick the best option."""
    # Group radio inputs by their name attribute
    all_radios = await page.query_selector_all('input[type="radio"]')
    groups: dict = defaultdict(list)
    for rb in all_radios:
        try:
            name = (await rb.get_attribute("name") or "").strip()
            if not name:
                name = await rb.evaluate("""el => {
                    let p = el.parentElement;
                    for (let i = 0; i < 8; i++) {
                        if (!p) break;
                        if (p.querySelectorAll('input[type="radio"]').length > 1)
                            return p.id || p.className || 'rg_' + p.innerText.slice(0,20);
                        p = p.parentElement;
                    }
                    return 'solo_' + Math.random();
                }""")
            groups[name].append(rb)
        except:
            continue

    seen_rq = set()
    for name, rbs in groups.items():
        try:
            # Skip if already answered
            any_checked = any([await rb.is_checked() for rb in rbs])
            if any_checked:
                continue

            # Find visible options
            visible = [rb for rb in rbs if await rb.is_visible()]
            if not visible:
                continue

            # Skip if all option labels are empty (phone dial-pad widgets etc.)
            sample_labels = []
            for rb in visible[:5]:
                rb_id = await rb.get_attribute("id")
                lbl_text = ""
                if rb_id:
                    lbl = await page.query_selector(f"label[for='{rb_id}']")
                    if lbl:
                        lbl_text = (await lbl.inner_text()).strip()
                if not lbl_text:
                    lbl_text = await rb.evaluate("el => { const w = el.closest('label') || el.parentElement; return w ? w.innerText.trim() : el.value || ''; }")
                sample_labels.append(lbl_text)
            if not any(sample_labels):
                continue  # all-empty labels = not a real question group

            # Get question text from nearest legend/fieldset/label ancestor
            question = await visible[0].evaluate("""el => {
                let node = el.parentElement;
                for (let i = 0; i < 12; i++) {
                    if (!node) break;
                    const leg = node.querySelector('legend');
                    if (leg && leg.innerText.trim()) return leg.innerText.trim();
                    const p = node.querySelector('p, h3, h4, [class*="label"], [class*="question"]');
                    if (p && p.innerText.trim() && p.innerText.trim().length > 5)
                        return p.innerText.trim();
                    node = node.parentElement;
                }
                return node ? (node.innerText || '').split('\\n')[0].trim() : '';
            }""")
            if not question:
                continue
            q_key = question.lower()[:80]
            if q_key in seen_rq:
                continue
            seen_rq.add(q_key)

            # Get option labels
            options = []
            for rb in visible:
                rb_id = await rb.get_attribute("id")
                lbl_text = ""
                if rb_id:
                    lbl = await page.query_selector(f"label[for='{rb_id}']")
                    if lbl:
                        lbl_text = (await lbl.inner_text()).strip()
                if not lbl_text:
                    lbl_text = await rb.evaluate("""el => {
                        const w = el.closest('label') || el.parentElement;
                        return w ? w.innerText.trim() : el.value || '';
                    }""")
                options.append((lbl_text or await rb.get_attribute("value") or "", rb))

            if not options:
                continue

            option_texts = [o[0] for o in options]
            answer = ask_ai(question, option_texts)
            print(f"\n  [radio] {question[:70]}")
            print(f"    Options: {option_texts}  →  AI: '{answer}'")

            # Find best match
            chosen = None
            for text, rb in options:
                if answer.lower().strip() == text.lower().strip():
                    chosen = (text, rb); break
            if not chosen:
                for text, rb in options:
                    if answer.lower() in text.lower() or text.lower() in answer.lower():
                        chosen = (text, rb); break
            if not chosen:
                chosen = options[0]  # fallback to first option

            text, rb = chosen
            print(f"    Selecting: '{text}'")
            # Click the label for the radio (more reliable than clicking the input)
            rb_id = await rb.get_attribute("id")
            if rb_id:
                lbl = await page.query_selector(f"label[for='{rb_id}']")
                if lbl and await lbl.is_visible():
                    await _js_click(page, lbl)
                    await page.wait_for_timeout(150)
                    continue
            # Fallback: JS click on the input itself
            await _js_click(page, rb)
            await page.wait_for_timeout(150)
        except Exception as e:
            print(f"  [radio] error: {e}")
            continue


async def fill_section(page):
    """4-pass fill for any Workday section: text → dropdowns → radio buttons → checkboxes."""
    # Debug: show page heading so we know which sub-page we're on
    try:
        heading = await page.evaluate("() => document.querySelector('h2,h3')?.innerText?.trim() || ''")
        if heading:
            print(f"  [fill] Page heading: '{heading[:80]}'")
        # Count visible selects and inputs
        sel_count = len([e for e in await page.query_selector_all('select') if await e.is_visible()])
        inp_count = len([e for e in await page.query_selector_all('input[type="text"],input[type="tel"]') if await e.is_visible()])
        print(f"  [fill] Visible: {sel_count} selects, {inp_count} text inputs")
    except:
        pass
    await fill_text_fields(page)
    await fill_dropdowns(page)
    await fill_radio_buttons(page)
    await fill_checkboxes(page)


# ── Main orchestration ────────────────────────────────────────────────────────

async def run():
    email = user_profile["email"]
    print(f"\n🔑 Workday email:    {email}")
    print(f"🔑 Workday password: {WD_PASSWORD}")
    print("   (Save this — you may need it to view application status)\n")

    async with async_playwright() as p:
        _headless = os.getenv("HEADLESS", "0") == "1"
        browser = await p.chromium.launch(headless=_headless, slow_mo=0)
        page    = await browser.new_page()

        print(f"Opening: {job_url}")
        await page.goto(job_url)
        await page.wait_for_timeout(2000)
        await dismiss_cookie_banner(page)

        # Try clicking Apply if we're still on the job listing page
        await handle_apply_button(page)

        prev_fp        = ""
        stall_count    = 0
        _withdrew_draft = False

        async def _fingerprint():
            """
            Page identity based on visible form content — changes when Workday
            navigates to a new section even in SPA mode where the URL never changes.
            """
            try:
                # 1. Active progress step label (most reliable)
                for sel in [
                    '[data-automation-id="progressStep--active"] [data-automation-id="progressStep--label"]',
                    '[aria-current="step"] span',
                ]:
                    el = await page.query_selector(sel)
                    if el:
                        txt = (await el.inner_text()).strip()
                        if txt:
                            return f"step:{txt}"
                # 1b. Try all progress step elements — pick the "current" one
                all_steps = await page.query_selector_all('[data-automation-id*="progressStep"]')
                for step_el in all_steps:
                    step_text = (await step_el.inner_text()).strip()
                    if "current" in step_text.lower():
                        # Extract just the step name (e.g. "Review")
                        import re as _re
                        m = _re.search(r'current step \d+ of \d+\s*\|?\s*(.+)', step_text, _re.IGNORECASE)
                        if m:
                            return f"step:{m.group(1).strip()[:40]}"
                        return f"step:{step_text[:40]}"

                # 2. Hash of visible question/label text — changes when form section changes
                fp = await page.evaluate("""() => {
                    // Collect text of visible form labels / legend / select widgets
                    const nodes = document.querySelectorAll(
                        'label, legend, [data-automation-id="selectWidget"], [role="group"] > div'
                    );
                    const parts = [];
                    for (const n of nodes) {
                        if (n.offsetParent !== null) {
                            const t = n.innerText.trim().slice(0, 40);
                            if (t) parts.push(t);
                            if (parts.length >= 5) break;
                        }
                    }
                    return parts.join('|');
                }""")
                if fp:
                    return fp
            except:
                pass
            return page.url[-80:]

        for step in range(35):
            await page.wait_for_timeout(1500)
            await dismiss_cookie_banner(page)
            section = await detect_section(page)
            curr_fp = await _fingerprint()
            print(f"\n=== Step {step+1}: {section.upper()} [{curr_fp[:40]}] ===")

            # Stall = fingerprint unchanged for 4 consecutive steps (robust for SPAs)
            # Don't count blank/loading pages (only utility bar visible) as real stalls
            only_utility = all(
                any(x in b for x in ["utilityButton", "utilityMenu"])
                for b in []  # evaluated lazily below
            )
            if curr_fp == prev_fp:
                stall_count += 1
            else:
                stall_count = 0
            prev_fp = curr_fp

            if stall_count >= 5:
                print("  [workday] ⚠ Page not advancing after 4 attempts — stopping")
                break

            if section == "account":
                await handle_account_screen(page, email, WD_PASSWORD)

            elif section == "resume_upload":
                await handle_resume_upload(page, RESUME_PATH)

            elif section == "review":
                if os.getenv("DRY_RUN", "0") == "1":
                    print("  [workday] DRY RUN — review page reached, NOT submitting. ✅")
                    break

                # Check for "Errors Found" on review page before submitting
                errors_found = await page.query_selector('[data-automation-id="reviewErrors"], [class*="reviewErrors"]')
                body = await page.evaluate("() => document.body.innerText")
                if not errors_found:
                    if any(x in body.lower() for x in ["errors found", "answer all required", "no response"]):
                        errors_found = True

                if errors_found:
                    print("  [workday] ⚠ Review page has errors — using Edit buttons to fix missing sections")

                    # Find which sub-page section names have "No Response" in the review body
                    _fixed_any = False
                    _body_lines = [l.strip() for l in body.split('\n') if l.strip()]
                    _error_sections = set()
                    for _i, _bline in enumerate(_body_lines):
                        if 'no response' not in _bline.lower():
                            continue
                        for _j in range(_i - 1, max(0, _i - 20), -1):
                            if re.search(r'\d+\s+of\s+\d+', _body_lines[_j]):
                                _error_sections.add(_body_lines[_j])
                                break
                    print(f"  [workday] Sections with No Response: {_error_sections}")

                    for _target_sec in list(_error_sections):
                        print(f"  [workday] Review→Edit: finding edit button for '{_target_sec}'")

                        # Strategy 1: JS DOM traversal — find section heading OUTSIDE progress bar,
                        # dump its container HTML and look for ANY Edit button (including hidden)
                        _js_result = await page.evaluate("""(sectionName) => {
                            const walker = document.createTreeWalker(
                                document.body, NodeFilter.SHOW_TEXT, null
                            );
                            let node;
                            while ((node = walker.nextNode())) {
                                if (node.textContent.trim() !== sectionName) continue;
                                // Skip text nodes inside the progress bar
                                let isNav = false;
                                let chk = node.parentElement;
                                while (chk && chk !== document.body) {
                                    const aid = chk.getAttribute('data-automation-id') || '';
                                    const role = chk.getAttribute('role') || '';
                                    if (aid.toLowerCase().includes('progressbar') ||
                                        aid.toLowerCase().includes('progressstep') ||
                                        role === 'navigation') {
                                        isNav = true; break;
                                    }
                                    chk = chk.parentElement;
                                }
                                if (isNav) continue;
                                // Found review-page section — walk up for ANY Edit button
                                // (including hidden ones — DO NOT filter by offsetParent)
                                let parent = node.parentElement;
                                for (let i = 0; i < 15; i++) {
                                    if (!parent || parent === document.body) break;
                                    for (const btn of parent.querySelectorAll('button,[role="button"],a')) {
                                        const t = (btn.innerText || btn.textContent || '').trim().toLowerCase();
                                        const aria = (btn.getAttribute('aria-label') || '').toLowerCase();
                                        const aid = (btn.getAttribute('data-automation-id') || '').toLowerCase();
                                        const styles = window.getComputedStyle(btn);
                                        if (t === 'edit' || aria.includes('edit') || aid.includes('edit')) {
                                            btn.click();
                                            return {
                                                clicked: true, level: i, text: t, aria: aria, aid: aid,
                                                display: styles.display,
                                                visibility: styles.visibility,
                                                opacity: styles.opacity
                                            };
                                        }
                                    }
                                    parent = parent.parentElement;
                                }
                                // No edit btn — return parent HTML for diagnosis
                                const h3El = node.parentElement;
                                return {
                                    clicked: false, found_text: true,
                                    h3_html: (h3El?.outerHTML || '').slice(0, 200),
                                    parent_html: (h3El?.parentElement?.outerHTML || '').slice(0, 800),
                                    gp_html: (h3El?.parentElement?.parentElement?.outerHTML || '').slice(0, 400)
                                };
                            }
                            return {clicked: false, found_text: false};
                        }""", _target_sec)
                        print(f"  [debug-js-edit] {_js_result}")

                        if _js_result and _js_result.get('clicked'):
                            print(f"  [workday] JS-clicked edit button for '{_target_sec}'")
                            await page.wait_for_timeout(2000)
                            await _wait_for_section_load(page, timeout_ms=10000)
                            _nav_sec = await detect_section(page)
                            print(f"  [workday] After JS-edit click: section={_nav_sec}")
                            if _nav_sec not in ("review", "unknown"):
                                _fixed_any = True
                                await fill_section(page)
                                await click_next(page)
                                for _fwd2 in range(8):
                                    if await detect_section(page) == "review":
                                        break
                                    await fill_section(page)
                                    await click_next(page)
                            else:
                                print(f"  [workday] ⚠ JS-edit click navigated to wrong section, trying H3 click")
                                _js_result = None  # fall through to other strategies

                        if not (_js_result and _js_result.get('clicked') and _fixed_any):
                            # Strategy 1.5: Hover over section heading to reveal hidden Edit button
                            _h3_sel = None
                            for _hx in await page.query_selector_all('h1,h2,h3,h4'):
                                try:
                                    if (await _hx.inner_text()).strip() == _target_sec:
                                        _h3_sel = _hx
                                        break
                                except:
                                    pass
                            if _h3_sel:
                                try:
                                    await _h3_sel.hover()
                                    await page.wait_for_timeout(600)
                                    _hover_result = await page.evaluate("""(sectionName) => {
                                        for (const h of document.querySelectorAll('h1,h2,h3,h4')) {
                                            if (h.textContent.trim() !== sectionName) continue;
                                            // Search parent containers for edit buttons
                                            let par = h.parentElement;
                                            for (let i = 0; i < 10; i++) {
                                                if (!par || par === document.body) break;
                                                for (const btn of par.querySelectorAll('button,[role="button"]')) {
                                                    const t = (btn.innerText||btn.textContent||'').trim().toLowerCase();
                                                    const aria = (btn.getAttribute('aria-label')||'').toLowerCase();
                                                    const aid = (btn.getAttribute('data-automation-id')||'').toLowerCase();
                                                    const s = window.getComputedStyle(btn);
                                                    if (t==='edit'||aria.includes('edit')||aid.includes('edit')) {
                                                        btn.click();
                                                        return {clicked:true,t,aria,aid,
                                                            display:s.display,vis:s.visibility,op:s.opacity};
                                                    }
                                                }
                                                par = par.parentElement;
                                            }
                                            return {clicked:false,
                                                parent_html:(h.parentElement?.outerHTML||'').slice(0,600)};
                                        }
                                        return {clicked:false};
                                    }""", _target_sec)
                                    print(f"  [debug-hover] {_hover_result}")
                                    if _hover_result and _hover_result.get('clicked'):
                                        await page.wait_for_timeout(2000)
                                        await _wait_for_section_load(page, timeout_ms=8000)
                                        _nav_sec_h = await detect_section(page)
                                        print(f"  [workday] After hover-edit: section={_nav_sec_h}")
                                        if _nav_sec_h not in ("review", "unknown"):
                                            _fixed_any = True
                                            await fill_section(page)
                                            await click_next(page)
                                            for _fwd2 in range(8):
                                                if await detect_section(page) == "review":
                                                    break
                                                await fill_section(page)
                                                await click_next(page)
                                except Exception as _he:
                                    print(f"  [debug-hover] exception: {_he}")

                        if not _fixed_any and not (_js_result and _js_result.get('clicked') and _fixed_any):
                            # Strategy 2: Click the H3 section header directly (may act as nav link)
                            _h3_clicked = await page.evaluate("""(sectionName) => {
                                for (const h of document.querySelectorAll('h1,h2,h3,h4')) {
                                    if (h.textContent.trim() === sectionName && h.offsetParent !== null) {
                                        h.click();
                                        return {clicked: true, tag: h.tagName, cls: h.className};
                                    }
                                }
                                return {clicked: false};
                            }""", _target_sec)
                            print(f"  [debug-h3-click] {_h3_clicked}")
                            if _h3_clicked and _h3_clicked.get('clicked'):
                                await page.wait_for_timeout(2000)
                                await _wait_for_section_load(page, timeout_ms=8000)
                                _nav_sec2 = await detect_section(page)
                                print(f"  [workday] After H3 click: section={_nav_sec2}")
                                if _nav_sec2 not in ("review", "unknown"):
                                    _fixed_any = True
                                    await fill_section(page)
                                    await click_next(page)
                                    for _fwd2 in range(8):
                                        if await detect_section(page) == "review":
                                            break
                                        await fill_section(page)
                                        await click_next(page)

                        if not _fixed_any:
                            # Strategy 3: Back-navigation from Review to find Q2
                            # Review→Back→Self Identify→Back→Q2?
                            print(f"  [workday] Strategy 3: Back-navigate from Review to reach '{_target_sec}'")
                            _backed = False
                            for _back_sel in [
                                '[data-automation-id="pageFooterBackButton"]',
                                '[data-automation-id="bottomNavigationBackButton"]',
                                'button:has-text("Back")',
                            ]:
                                for _bb in await page.query_selector_all(_back_sel):
                                    if await _bb.is_visible():
                                        await _js_click(page, _bb)
                                        print(f"  [workday] ← Back from Review")
                                        await page.wait_for_timeout(2000)
                                        await _wait_for_section_load(page, timeout_ms=8000)
                                        _backed = True
                                        break
                                if _backed:
                                    break
                            if _backed:
                                # Check if we landed on Q2 or need another Back
                                for _back2 in range(3):
                                    _cur_label = await _active_step_label()
                                    _cur_sec = await detect_section(page)
                                    print(f"  [workday] After back {_back2+1}: sec={_cur_sec} label='{_cur_label[:50]}'")
                                    if _target_sec in _cur_label or (_cur_sec == "questions" and "2 of 2" in _cur_label):
                                        print(f"  [workday] ✓ Reached '{_target_sec}' via Back navigation")
                                        _fixed_any = True
                                        await fill_section(page)
                                        await click_next(page)
                                        for _fwd2 in range(8):
                                            if await detect_section(page) == "review":
                                                break
                                            await fill_section(page)
                                            await click_next(page)
                                        break
                                    # Take another Back step
                                    _backed2 = False
                                    for _back_sel in [
                                        '[data-automation-id="pageFooterBackButton"]',
                                        '[data-automation-id="bottomNavigationBackButton"]',
                                    ]:
                                        for _bb in await page.query_selector_all(_back_sel):
                                            if await _bb.is_visible():
                                                await _js_click(page, _bb)
                                                print(f"  [workday] ← Back step {_back2+2}")
                                                await page.wait_for_timeout(2000)
                                                await _wait_for_section_load(page, timeout_ms=8000)
                                                _backed2 = True
                                                break
                                        if _backed2:
                                            break
                                    if not _backed2:
                                        break

                        if not _fixed_any:
                            # Strategy 4: dump all visible buttons for diagnosis
                            _all_btns = await page.evaluate("""() =>
                                Array.from(document.querySelectorAll('button,[role="button"],a'))
                                .filter(el => el.offsetParent !== null).map(el => ({
                                    tag: el.tagName,
                                    aid: el.getAttribute('data-automation-id') || '',
                                    aria: el.getAttribute('aria-label') || '',
                                    txt: (el.innerText || '').trim().slice(0, 60)
                                }))
                            """)
                            print(f"  [debug-all-btns] {len(_all_btns)} visible buttons:")
                            for _b in _all_btns:
                                print(f"    {_b}")
                            print(f"  [workday] ⚠ Could not find edit button for '{_target_sec}'")

                    if not _fixed_any:
                        print("  [workday] ⚠ No sections fixed — stopping to avoid infinite loop")
                        break

                    stall_count = 0
                    continue  # re-enter loop to re-check review page

                print("  [workday] Review page — submitting...")
                submission_time = time.time()
                submitted = False
                for sel in [
                    '[data-automation-id="bottomNavigationSubmitButton"]',
                    '[data-automation-id="click_filter"][aria-label="Submit"]',
                    '[aria-label="Submit"][role="button"]',
                    'button:has-text("Submit")',
                    'button:has-text("Submit Application")',
                    'button:has-text("Submit My Application")',
                ]:
                    for btn in await page.query_selector_all(sel):
                        if await btn.is_visible():
                            await _js_click(page, btn)
                            print("  [workday] Submit clicked — waiting for confirmation...")
                            submitted = True
                            await page.wait_for_timeout(5000)
                            # Verify submission actually succeeded
                            post_body = await page.evaluate("() => document.body.innerText")
                            if any(x in post_body.lower() for x in [
                                "thank you", "application received", "successfully submitted",
                                "application complete", "confirmation number"
                            ]):
                                print("✅ Application submitted successfully!")
                            elif any(x in post_body.lower() for x in ["no response", "errors found", "required"]):
                                print("  [workday] ⚠ Submit failed — Review still has errors, retrying fix")
                                submitted = False
                                stall_count = 0
                            else:
                                print("✅ Application submitted! (unverified — check browser)")
                            if submitted:
                                await handle_verification(page, submission_time)
                            break
                    if submitted:
                        break
                if not submitted and stall_count == 0:
                    # Submit failed due to errors — re-enter main loop to fix
                    continue
                if not submitted:
                    print("  [workday] ⚠ Submit button not found — check browser")
                break

            else:
                # my_information, my_experience, questions, self_identify, unknown

                # Get sub-page label from progress bar (NOT h2/h3 which shows the job title)
                async def _active_step_label():
                    for _sel in [
                        '[data-automation-id="progressStep--active"] [data-automation-id="progressStep--label"]',
                        '[aria-current="step"] [data-automation-id="progressStep--label"]',
                        '[aria-current="step"] span',
                    ]:
                        _el = await page.query_selector(_sel)
                        if _el:
                            _t = (await _el.inner_text()).strip()
                            if _t:
                                return _t
                    # Also scan all h1/h2/h3/h4 for one containing "X of N"
                    try:
                        return await page.evaluate("""() => {
                            for (const el of document.querySelectorAll('h1,h2,h3,h4')) {
                                const t = el.innerText.trim();
                                if (/\\d+\\s+of\\s+\\d+/i.test(t)) return t;
                            }
                            return '';
                        }""")
                    except:
                        return ""

                _prev_step_label = await _active_step_label()
                print(f"  [workday] Active step label: '{_prev_step_label[:60]}'")

                await fill_section(page)
                advanced = await click_next(page)
                if not advanced:
                    print("  [workday] ⚠ No Next button — waiting 10s for page to load...")
                    await _wait_for_section_load(page, timeout_ms=10000)
                    advanced = await click_next(page)
                    if not advanced:
                        print("  [workday] ⚠ Still no Next button — continuing to next step")

                # Detect if Workday skipped a numbered sub-page (e.g. "1 of 2" → jumped past "2 of 2")
                # This happens when a stale draft marks a sub-page as already visited.
                _m = re.search(r'(\d+)\s+of\s+(\d+)', _prev_step_label, re.IGNORECASE) if _prev_step_label else None
                if _m:
                    _cur_sub   = int(_m.group(1))
                    _total_sub = int(_m.group(2))
                    if _cur_sub < _total_sub:
                        await page.wait_for_timeout(800)
                        _new_step_label = await _active_step_label()
                        print(f"  [workday] New step label: '{_new_step_label[:60]}'")
                        _nm = re.search(r'(\d+)\s+of\s+(\d+)', _new_step_label, re.IGNORECASE) if _new_step_label else None
                        _actual_sub = int(_nm.group(1)) if _nm else 0
                        if _actual_sub != _cur_sub + 1:
                            print(f"  [workday] ⚠ Skipped sub-page {_cur_sub+1} of {_total_sub} — withdrawing stale draft")
                            if not _withdrew_draft:
                                _withdrew_draft = True
                                # ── Withdraw stale draft so Q2 won't be skipped on re-apply ──
                                try:
                                    # Step 1: go to Candidate Home
                                    for _ch_sel in [
                                        '[data-automation-id="navigationItem-Candidate Home"]',
                                        'button:has-text("Candidate Home")',
                                    ]:
                                        for _ch_el in await page.query_selector_all(_ch_sel):
                                            if await _ch_el.is_visible():
                                                await _js_click(page, _ch_el)
                                                await page.wait_for_timeout(3000)
                                                await _wait_for_section_load(page, timeout_ms=10000)
                                                break
                                    _ch_body = await page.evaluate("() => document.body.innerText")
                                    print(f"  [debug-ch] Candidate Home first 400: {_ch_body[:400]}")

                                    # Step 2: find and click Withdraw / Retract for this application
                                    # Workday puts per-row actions in an "Actions" dropdown
                                    _withdrew_ok = False

                                    async def _try_withdraw_from_current_page():
                                        """Look for Withdraw button on current page."""
                                        nonlocal _withdrew_ok
                                        for _wd_btn in await page.query_selector_all('button,[role="button"],a'):
                                            try:
                                                _wt = (await _wd_btn.inner_text()).strip().lower()
                                                if any(x in _wt for x in ['withdraw','retract','cancel application','delete']):
                                                    if await _wd_btn.is_visible():
                                                        print(f"  [workday] Clicking withdraw: '{_wt[:40]}'")
                                                        await _js_click(page, _wd_btn)
                                                        await page.wait_for_timeout(2000)
                                                        # Confirm dialog
                                                        for _cf_sel in [
                                                            'button:has-text("OK")',
                                                            'button:has-text("Yes")',
                                                            'button:has-text("Withdraw")',
                                                            'button:has-text("Confirm")',
                                                            'button:has-text("Submit")',
                                                        ]:
                                                            for _cf in await page.query_selector_all(_cf_sel):
                                                                if await _cf.is_visible():
                                                                    await _js_click(page, _cf)
                                                                    await page.wait_for_timeout(2000)
                                                                    break
                                                        _withdrew_ok = True
                                                        print("  [workday] ✓ Draft withdrawn")
                                                        return True
                                            except:
                                                continue
                                        return False

                                    # First try direct Withdraw buttons on Candidate Home
                                    await _try_withdraw_from_current_page()

                                    if not _withdrew_ok:
                                        # Click the application row/link to open it and look for Withdraw
                                        for _app_el in await page.query_selector_all('button,[role="button"],a,[data-automation-id*="row"]'):
                                            try:
                                                _at = (await _app_el.inner_text()).strip()
                                                if len(_at) > 5 and await _app_el.is_visible() and not any(
                                                    x in _at.lower() for x in ['careers','candidate home','settings','english','active','inactive']
                                                ):
                                                    print(f"  [workday] Clicking app row: '{_at[:40]}'")
                                                    await _js_click(page, _app_el)
                                                    await page.wait_for_timeout(2000)
                                                    await _try_withdraw_from_current_page()
                                                    if _withdrew_ok:
                                                        break
                                                    # Try clicking "Actions" button on this page
                                                    for _act_el in await page.query_selector_all('button,[role="button"]'):
                                                        _act_t = (await _act_el.inner_text()).strip().lower()
                                                        if 'action' in _act_t and await _act_el.is_visible():
                                                            print(f"  [workday] Clicking Actions: '{_act_t[:20]}'")
                                                            await _js_click(page, _act_el)
                                                            await page.wait_for_timeout(1000)
                                                            await _try_withdraw_from_current_page()
                                                            if _withdrew_ok:
                                                                break
                                                    if _withdrew_ok:
                                                        break
                                            except:
                                                continue

                                    if not _withdrew_ok:
                                        print("  [workday] ⚠ Withdraw button not found — dumping ALL buttons on current page:")
                                        for _chb in await page.query_selector_all('button,[role="button"],a'):
                                            try:
                                                _cht = (await _chb.inner_text()).strip()[:60]
                                                _chaid = _chb.get_attribute and (await _chb.get_attribute('data-automation-id') or '')
                                                if await _chb.is_visible():
                                                    print(f"    txt='{_cht}' aid='{_chaid}'")
                                            except:
                                                pass

                                    # Step 3: navigate back to job URL and click Apply
                                    print(f"  [workday] Re-navigating to job URL for fresh apply")
                                    await page.goto(job_url)
                                    await page.wait_for_timeout(3000)
                                    await dismiss_cookie_banner(page)
                                    await handle_apply_button(page)
                                    stall_count = 0
                                    prev_fp = ""
                                except Exception as _we:
                                    print(f"  [workday] ⚠ Withdrawal error: {_we}")
                            else:
                                print(f"  [workday] ⚠ Skipped again after withdrawal — will try Review page fix")

        print("\n   Browser will stay open — close it manually when done.")
        await page.wait_for_event("close", timeout=0)


if __name__ == "__main__":
    asyncio.run(run())
