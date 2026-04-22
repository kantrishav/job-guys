
import asyncio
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

GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")

RESUME_PATH = os.getenv("BOT_RESUME_PATH", "resume.pdf")

def extract_resume_text(path):
    text = ""
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            text += (page.extract_text() or "") + "\n"
    return text

resume_text = extract_resume_text(RESUME_PATH)

def extract_profile_from_resume(text):
    """Use AI to pull contact details directly from the resume."""
    prompt = f"""Extract the following fields from this resume.
Return ONLY a JSON object with these exact keys. If a field is not found, use empty string "".

Keys: first_name, last_name, email, phone, city, linkedin, website, visa

Resume:
{text[:3000]}
"""
    res = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"}
    )
    import json
    data = json.loads(res.choices[0].message.content)
    return {
        "name": f"{data.get('first_name', '')} {data.get('last_name', '')}".strip(),
        "email": data.get("email", ""),
        "phone": data.get("phone", ""),
        "city": data.get("city", ""),
        "linkedin": data.get("linkedin", ""),
        "website": data.get("website", ""),
        "visa": data.get("visa", "F1 OPT"),
        "resume_path": RESUME_PATH,
    }

print("Extracting profile from resume...")
user_profile = extract_profile_from_resume(resume_text)
print(f"  Name:     {user_profile['name']}")
print(f"  Email:    {user_profile['email']}")
print(f"  Phone:    {user_profile['phone']}")
print(f"  City:     {user_profile['city']}")
print(f"  LinkedIn: {user_profile['linkedin']}")
print(f"  Visa:     {user_profile['visa']}")

# ── AI ────────────────────────────────────────────────────────────────────────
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
        messages=[{"role": "user", "content": prompt}]
    )
    raw = res.choices[0].message.content.strip()
    return raw.lstrip("-•* ").replace("**", "").replace("__", "").strip()


def ask_ai_checkboxes(question, options):
    """Returns list of option texts the AI wants to check."""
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
        messages=[{"role": "user", "content": prompt}]
    )
    lines = res.choices[0].message.content.strip().split("\n")
    return [l.lstrip("-•* ").replace("**", "").strip() for l in lines if l.strip()]


# ── GET LABEL ─────────────────────────────────────────────────────────────────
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


# ── PICK DROPDOWN OPTION ──────────────────────────────────────────────────────
async def pick_option(page, question):
    await page.wait_for_timeout(350)
    option_els = []
    for sel in ["[role='option']", "[role='listbox'] li", ".select__option",
                ".Select-option", "[class*='-option']"]:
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
        if t and t not in seen and len(t) < 300:
            seen.add(t)
            options.append((t, el))
    if not options:
        return

    texts = [o[0] for o in options]
    answer = ask_ai(question, texts)
    print(f"    AI: '{answer}'")

    for text, el in options:
        if answer.lower().strip() == text.lower().strip():
            await el.click(); await page.wait_for_timeout(150); return
    for text, el in options:
        if answer.lower() in text.lower() or text.lower() in answer.lower():
            await el.click(); await page.wait_for_timeout(150); return

    # Privacy fallback for demographic questions
    for text, el in options:
        if any(p in text.lower() for p in ["don't wish", "prefer not", "decline", "none of the above"]):
            print(f"    Privacy fallback: '{text}'")
            await el.click(); await page.wait_for_timeout(150); return

    print(f"    Fallback to first: '{options[0][0]}'")
    await options[0][1].click()
    await page.wait_for_timeout(150)


# ── GMAIL VERIFICATION ───────────────────────────────────────────────────────
def fetch_verification_code(since_time, timeout=120):
    """Poll Gmail inbox for a verification code email. Returns the code or None."""
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        print("  [gmail] No credentials set in .env — skipping email check.")
        return None

    print(f"  [gmail] Polling inbox for verification email (up to {timeout}s)...")
    deadline = time.time() + timeout

    while time.time() < deadline:
        try:
            with MailBox("imap.gmail.com").login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD) as mb:
                import datetime as _dt
                msgs = list(mb.fetch(AND(date_gte=_dt.date.today()), mark_seen=False))
                print(f"  [gmail] Found {len(msgs)} email(s) today.")
                for msg in reversed(msgs):
                    # Normalize date to UTC timestamp
                    if msg.date:
                        try:
                            msg_ts = msg.date.timestamp()
                        except Exception:
                            msg_ts = since_time + 1  # assume new if can't parse
                    else:
                        msg_ts = since_time + 1

                    print(f"  [gmail] Checking: '{msg.subject}' | ts_diff={msg_ts - since_time:.1f}s")

                    if msg_ts < since_time - 10:  # 10s grace period
                        print(f"  [gmail]   → Skipped (arrived before submission)")
                        continue

                    subject = (msg.subject or "").lower()
                    raw_body = msg.text or ""
                    if not raw_body and msg.html:
                        # Strip HTML tags for plain text
                        raw_body = re.sub(r'<[^>]+>', ' ', msg.html)
                    body_lower = raw_body.lower()

                    keywords = ["verify", "verification", "code", "confirm", "otp", "token", "complete", "security"]
                    if not any(kw in subject or kw in body_lower for kw in keywords):
                        print(f"  [gmail]   → Skipped (no verification keywords)")
                        continue

                    print(f"  [gmail]   → Keyword match! Asking AI to extract code...")
                    print(f"  [gmail]   Body snippet: {raw_body[:300]!r}")

                    ai_reply = client.chat.completions.create(
                        model="gpt-4o-mini",
                        messages=[
                            {"role": "system", "content":
                                "You extract verification/security codes from emails. "
                                "Reply with ONLY the code itself — no explanation, no punctuation. "
                                "If no code is found, reply with: NONE"},
                            {"role": "user", "content":
                                f"Subject: {msg.subject}\n\nBody:\n{raw_body[:1000]}"},
                        ],
                        max_tokens=20,
                        temperature=0,
                    ).choices[0].message.content.strip()

                    if ai_reply and ai_reply.upper() != "NONE":
                        print(f"  [gmail] Extracted code (AI): {ai_reply}  (subject: {msg.subject})")
                        return ai_reply

                    print(f"  [gmail]   → AI could not find a code in this email.")
        except Exception as e:
            print(f"  [gmail] Error: {e}")

        time.sleep(5)

    print("  [gmail] No verification email found within timeout.")
    return None


async def handle_verification(page, since_time):
    """Check if the page has a verification code field and fill it from Gmail."""
    print("  [verification] Checking for security code field...")
    await page.wait_for_timeout(5000)  # give page time to render verification UI

    # ── Detect 8-box single-character pattern (Greenhouse security code) ──────
    single_char_inputs = await page.query_selector_all(
        "input[maxlength='1']:not([type='hidden'])"
    )
    visible_single = [el for el in single_char_inputs
                      if await el.is_visible()]

    if len(visible_single) >= 4:
        print(f"  [gmail] Detected {len(visible_single)}-box security code field. Checking Gmail...")
        code = fetch_verification_code(since_time)
        if not code:
            print("  [gmail] Could not retrieve code — please enter it manually.")
            return
        print(f"  [gmail] Verification code from email: {code}")
        # Trim/pad to match number of boxes
        code = code[:len(visible_single)]
        for i, box in enumerate(visible_single[:len(code)]):
            await box.click()
            await box.fill(code[i])
            await page.wait_for_timeout(80)
        print(f"  [gmail] Entered code '{code}' into {len(visible_single)}-box field.")
        await page.wait_for_timeout(500)
        for sel in ["button[type='submit']", "button:has-text('Verify')",
                    "button:has-text('Confirm')", "button:has-text('Submit')"]:
            btn = await page.query_selector(sel)
            if btn and await btn.is_visible():
                await btn.click()
                print("  [gmail] Clicked verify/submit button.")
                break
        return

    # ── Fallback: single input field ─────────────────────────────────────────
    verify_input = None
    for sel in [
        "input[placeholder*='code' i]", "input[placeholder*='verify' i]",
        "input[placeholder*='otp' i]", "input[placeholder*='token' i]",
        "input[name*='code' i]", "input[name*='verify' i]",
        "input[type='number'][maxlength]", "input[type='text'][maxlength='6']",
        "input[type='text'][maxlength='8']",
    ]:
        el = await page.query_selector(sel)
        if el and await el.is_visible():
            verify_input = el
            break

    if not verify_input:
        print("  [gmail] No verification field detected on page.")
        return

    print("  [gmail] Verification field detected! Checking Gmail...")
    code = fetch_verification_code(since_time)
    if not code:
        print("  [gmail] Could not retrieve code — please enter it manually.")
        return

    await verify_input.fill(code)
    await page.wait_for_timeout(500)

    # Click confirm/verify button
    for sel in ["button[type='submit']", "button:has-text('Verify')",
                "button:has-text('Confirm')", "button:has-text('Submit')"]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await btn.click()
            print(f"  [gmail] Code submitted!")
            break


# ── MAIN ──────────────────────────────────────────────────────────────────────
job_url = os.getenv("BOT_JOB_URL", "https://job-boards.greenhouse.io/purestorage/jobs/7684108?gh_src=1ev8671")

async def run():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False, slow_mo=0)
        page = await browser.new_page()

        print("Opening job page...")
        await page.goto(job_url)
        await page.wait_for_timeout(2000)

        # Dismiss cookie banners before doing anything else
        for cookie_text in ["Accept", "Accept All", "Accept Cookies", "I Accept", "OK", "Got it"]:
            try:
                btn = page.locator(f"button:has-text('{cookie_text}')").first
                if await btn.is_visible(timeout=1000):
                    await btn.click()
                    await page.wait_for_timeout(500)
                    print(f"  Dismissed cookie banner: '{cookie_text}'")
                    break
            except:
                pass

        try:
            await page.click("text=Apply for this job", timeout=5000)
            print("Clicked Apply")
        except:
            pass
        await page.wait_for_timeout(1500)

        # Scroll through entire page to trigger lazy-loaded elements
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await page.wait_for_timeout(800)
        await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(500)

        # ── PASS 1: Text inputs & textareas ──────────────────────────
        print("\n=== PASS 1: Text fields ===")
        # Scroll field into view as we go — query all first (includes below-fold)
        fields = await page.query_selector_all(
            "input[type='text'], input[type='email'], input[type='tel'], "
            "input[type='url'], input:not([type]), textarea"
        )
        for field in fields:
            try:
                if not await field.is_visible():
                    continue
                if (await field.get_attribute("readonly")) is not None:
                    continue

                question = await get_label(page, field)
                if not question:
                    continue

                q = question.lower()
                tag = await field.evaluate("el => el.tagName")

                # Skip fields that belong to a custom dropdown (combobox input)
                role = (await field.get_attribute("role") or "").lower()
                if role == "combobox":
                    continue
                parent_role = await field.evaluate("""el => {
                    const p = el.closest('[role="combobox"]') || el.closest('[role="listbox"]');
                    return p ? p.getAttribute('role') : '';
                }""")
                if parent_role:
                    continue

                if "first" in q and "name" in q:
                    val = user_profile["name"].split()[0]
                elif "last" in q and "name" in q:
                    val = user_profile["name"].split()[-1]
                elif "email" in q:
                    val = user_profile["email"]
                elif "phone" in q or "telephone" in q:
                    val = user_profile["phone"]
                elif "visa" in q or "work auth" in q or "authorization" in q:
                    val = user_profile["visa"]
                elif "linkedin" in q:
                    val = user_profile.get("linkedin") or ask_ai(question)
                elif "website" in q or "portfolio" in q:
                    val = user_profile.get("website") or ask_ai(question)
                elif "city" in q and "location" in q:
                    # Typeahead — type and pick first suggestion
                    print(f"  [typeahead] {question[:55]}")
                    await field.click(force=True)
                    await field.type(user_profile["city"], delay=30)
                    await page.wait_for_timeout(800)
                    for sel in ["[role='option']", "[role='listbox'] li"]:
                        suggestions = [s for s in await page.query_selector_all(sel) if await s.is_visible()]
                        if suggestions:
                            await suggestions[0].click()
                            break
                    continue
                else:
                    val = ask_ai(question)

                print(f"  [{tag}] {question[:55]} -> {val[:55]}")
                await field.scroll_into_view_if_needed()
                await field.fill(val)
                await page.wait_for_timeout(30)

            except Exception as e:
                print(f"  [text error] {e}")
                continue

        # ── PASS 2: Custom dropdowns ──────────────────────────────────
        print("\n=== PASS 2: Custom dropdowns ===")
        triggers = await page.query_selector_all(
            "button, [role='combobox'], [role='button'], "
            "[class*='select__control'], [class*='Select-control'], "
            "[aria-haspopup='listbox'], [aria-haspopup='true']"
        )

        seen_q = set()
        for trigger in triggers:
            try:
                if not await trigger.is_visible():
                    continue

                aria = (await trigger.get_attribute("aria-label") or "").lower()
                if any(w in aria for w in ["flyout", "toggle", "chevron"]):
                    continue

                inner = (await trigger.inner_text()).strip().lower()
                if "select..." not in inner and inner not in ["", "select", "choose"]:
                    continue

                question = await get_label(page, trigger)
                if not question:
                    continue

                q_key = question.lower()[:70]
                if any(w in q_key for w in ["flyout", "toggle", "chevron"]):
                    continue
                if q_key in seen_q:
                    continue
                seen_q.add(q_key)

                print(f"\n  [dropdown] {question[:65]}")
                await trigger.scroll_into_view_if_needed()
                await trigger.click()
                await pick_option(page, question)
                await page.wait_for_timeout(100)

            except Exception as e:
                print(f"  [dropdown error] {e}")
                continue

        # ── PASS 3: Checkbox groups (grouped by shared name attribute) ─
        print("\n=== PASS 3: Checkboxes ===")
        all_checkboxes = await page.query_selector_all("input[type='checkbox']")

        groups = defaultdict(list)
        for cb in all_checkboxes:
            try:
                name = (await cb.get_attribute("name") or "").strip()
                if not name:
                    # Fall back to parent container id/class as group key
                    name = await cb.evaluate("""el => {
                        let p = el.parentElement;
                        for (let i = 0; i < 6; i++) {
                            if (!p) break;
                            if (p.querySelectorAll('input[type="checkbox"]').length > 1)
                                return p.className + p.id;
                            p = p.parentElement;
                        }
                        return el.id || 'single_' + Math.random();
                    }""")
                groups[name].append(cb)
            except:
                continue

        seen_cb_q = set()
        for name, cbs in groups.items():
            try:
                if len(cbs) < 2:
                    # Single checkbox — auto-check if it looks like acknowledgment/consent
                    cb = cbs[0]
                    label_text = await cb.evaluate("""el => {
                        const id = el.id;
                        if (id) {
                            const lbl = document.querySelector('label[for="' + id + '"]');
                            if (lbl) return lbl.innerText.trim();
                        }
                        const wrap = el.closest('label') || el.parentElement;
                        return wrap ? wrap.innerText.trim() : el.value || '';
                    }""")
                    keywords = ["acknowledge", "agree", "confirm", "consent", "policy",
                                "terms", "accept", "certify", "authorize", "privacy"]
                    if any(kw in label_text.lower() for kw in keywords):
                        if not await cb.is_checked():
                            print(f"  [checkbox] Auto-checking consent: '{label_text[:65]}'")
                            cb_id = await cb.get_attribute("id")
                            clicked = False
                            if cb_id:
                                lbl = await page.query_selector(f"label[for='{cb_id}']")
                                if lbl and await lbl.is_visible():
                                    await lbl.click()
                                    clicked = True
                            if not clicked:
                                await cb.click(force=True)
                            await page.wait_for_timeout(80)
                    continue

                # Find the GROUP label (legend/section header above the checkboxes)
                question = await cbs[0].evaluate("""el => {
                    let node = el.parentElement;
                    for (let i = 0; i < 10; i++) {
                        if (!node) break;
                        // Look for a legend or label that is NOT a direct label for this checkbox
                        const legend = node.querySelector('legend, h3, h4, [class*="label"]');
                        if (legend && legend.innerText && legend.innerText.trim()) {
                            return legend.innerText.trim();
                        }
                        // Check if the parent has multiple checkboxes — that makes it a group
                        const cbs = node.querySelectorAll('input[type="checkbox"]');
                        if (cbs.length > 1) {
                            // Look for a sibling label/header before the checkboxes
                            const prev = node.previousElementSibling;
                            if (prev && prev.innerText) return prev.innerText.trim();
                            // Or the parent's first label
                            const lbl = node.closest('[class*="field"], fieldset, section')?.querySelector('label, legend');
                            if (lbl && lbl.innerText) return lbl.innerText.trim();
                        }
                        node = node.parentElement;
                    }
                    return '';
                }""")
                if not question:
                    continue

                q_key = question.lower()[:70]
                if q_key in seen_cb_q:
                    continue
                seen_cb_q.add(q_key)

                print(f"\n  [checkbox group] {question[:65]}")

                # Get label text for each checkbox
                cb_options = []
                for cb in cbs:
                    cb_id = await cb.get_attribute("id")
                    lbl_text = ""
                    if cb_id:
                        lbl = await page.query_selector(f"label[for='{cb_id}']")
                        if lbl:
                            lbl_text = (await lbl.inner_text()).strip()
                    if not lbl_text:
                        lbl_text = await cb.evaluate("""el => {
                            const wrap = el.closest('label') || el.parentElement;
                            return wrap ? wrap.innerText.trim() : el.value || '';
                        }""")
                    if lbl_text:
                        cb_options.append((lbl_text, cb))

                texts = [o[0] for o in cb_options]
                if not texts:
                    continue

                to_check = ask_ai_checkboxes(question, texts)
                print(f"    AI selects: {to_check}")

                for text, cb in cb_options:
                    should = any(
                        tc.lower().strip() in text.lower() or text.lower() in tc.lower().strip()
                        for tc in to_check
                    )
                    if should and not await cb.is_checked():
                        await cb.click()
                        await page.wait_for_timeout(80)

            except Exception as e:
                print(f"  [checkbox error] {e}")
                continue

        # ── Resume upload ─────────────────────────────────────────────
        print("\n=== Resume Upload ===")
        try:
            for f in await page.query_selector_all('input[type="file"]'):
                try:
                    await f.set_input_files(user_profile["resume_path"])
                    print("  Uploaded resume.pdf")
                except:
                    pass
        except Exception as e:
            print(f"  [resume error] {e}")

        print("\n✅ Form filled! Auto-submitting...")

        # ── Submit application ────────────────────────────────────────
        print("\n=== Submitting Application ===")

        # Collect all visible buttons/inputs on the page
        all_btns = await page.query_selector_all(
            "button, input[type='submit'], input[type='button'], a[role='button']"
        )
        _cookie_skip = {"accept", "deny", "decline", "manage preferences",
                        "cookie preferences", "accept all", "reject all",
                        "deny non-essential", "i accept", "got it"}
        btn_options = []
        for b in all_btns:
            try:
                if not await b.is_visible():
                    continue
                text = (await b.inner_text()).strip() or (await b.get_attribute("value") or "").strip()
                if text and text.lower() not in _cookie_skip:
                    btn_options.append((text, b))
            except:
                continue

        if not btn_options:
            print("⚠️  No buttons found — please submit manually.")
        else:
            # Ask AI which button is the submit/apply button
            btn_texts = [o[0] for o in btn_options]
            best = ask_ai(
                "Which of these buttons submits or applies for a job application? "
                "Pick the one most likely to finalize/submit the application.",
                btn_texts
            )
            print(f"  Buttons found: {btn_texts}")
            print(f"  AI picked: '{best}'")

            # Find and click the matched button
            clicked = False
            for text, btn in btn_options:
                if best.lower().strip() in text.lower() or text.lower() in best.lower().strip():
                    await btn.scroll_into_view_if_needed()
                    await page.wait_for_timeout(300)
                    url_before = page.url
                    await btn.click()
                    submission_time = time.time()
                    await page.wait_for_timeout(4000)
                    if page.url != url_before:
                        print(f"✅ Submitted! Redirected to: {page.url}")
                    else:
                        print("✅ Clicked submit! Check the browser for confirmation.")
                    clicked = True

                    # Check if a verification code is required
                    await handle_verification(page, submission_time)
                    break

            if not clicked:
                print("⚠️  Could not match submit button — please click manually.")

        print("   Browser will stay open — close it manually when done.")
        await page.wait_for_event("close", timeout=0)


if __name__ == "__main__":
    asyncio.run(run())
