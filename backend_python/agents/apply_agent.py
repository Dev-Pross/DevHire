#!/usr/bin/env python3
"""
LinkedIn Easy-Apply AUTO-APPLIER - ENHANCED VERSION
──────────────────────────────────────────────────
• Added city/country/location handling
• Fixed resume upload issue
• Added known technologies database
• Improved Easy Apply button detection
"""

import asyncio, json, logging, base64, mimetypes, re, os, random, math, threading
from pathlib import Path
import pymupdf as fitz
from agents.pdf_utils import extract_pdf_text_from_url
from playwright.async_api import (
    FilePayload,
    async_playwright,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from database.linkedin_context import get_linkedin_context, save_linkedin_context, clear_linkedin_context
from config import LINKEDIN_CONTEXT_OPTIONS
from pdf2image import convert_from_bytes
import pytesseract
from playwright_stealth.stealth import Stealth
from config import GROQ_API
from groq import Groq
import requests
from config import LINKEDIN_ID, LINKEDIN_PASSWORD
from agents.easy_apply_form import (
    FORM_SEL, OVERLAY_SEL, MARK_FORM_JS, STEP_SIGNATURE_JS, FORM_PROBLEMS_JS,
    SELECT_RESUME_JS, MARK_BAD_EDUCATION_JS, same_school,
)
from agents.joining_date import asks_availability, asks_joining_date, date_texts, joining_date, notice_days

client = Groq(
    api_key=GROQ_API,
)
model = os.getenv("GROQ_SCOUT_MODEL", "qwen/qwen3.8-27b")

HEADLESS = os.getenv("PLAYWRIGHT_HEADLESS", "true").lower() == "true" 
ENABLE_RESUME_TAILORING = True  # Set to True to re-enable Gemini resume tailoring


# ────────────────────────── CONSTANTS ──────────────────────────

# client = genai.Client(api_key=GOOGLE_API)

LINKEDIN_LOGIN_URL = "https://www.linkedin.com/login"
RESUME_FILENAME = "RESUME.pdf"
RESUME_MIMETYPE = mimetypes.guess_type(RESUME_FILENAME)[0] or "application/pdf"
SHORT_TO = 8_000
FIELD_TIMEOUT = 4_000      # longest wait on one form field; Playwright's own default is 30 s
MAX_STUCK_CLICKS = 4       # clicks on the same step before the form is given up

# Profile settings
MY_GENERAL_EXPERIENCE = "1"
MY_KNOWN_TECH_EXPERIENCE = "0.6"
MY_UNKNOWN_TECH_EXPERIENCE = "0"
MY_EMPLOYMENT_EXPERIENCE = "0"
MY_HANDS_ON_EXPERIENCE = "1"
MY_CURRENT_CTC = "0"
MY_EXPECTED_CTC = "600000"  # 6 LPA for better opportunities
MY_NOTICE_PERIOD = "0"
FIRST_NAME = ""
LAST_NAME = ""
EMAIL = ""
PHONE = ""

# Personal location details - UPDATE THESE WITH YOUR INFO
MY_CURRENT_CITY = "Hyderabad, Andhra Pradesh"
MY_CURRENT_STATE = "Andhra Pradesh"
MY_CURRENT_COUNTRY = "India"
MY_FULL_LOCATION = f"{MY_CURRENT_CITY}, {MY_CURRENT_COUNTRY}"
MY_LINKEDIN_URL = ""
MY_GITHUB_URL = ""
MY_PORTFOLIO_URL = ""
MY_EDUCATION = []

# Candidate technologies database (dynamic, populated exclusively per user profile)
DEFAULT_KNOWN_TECHNOLOGIES: list[str] = []
KNOWN_TECHNOLOGIES: list[str] = []

MAX_DAILY_APPLICATIONS = 40  # Soft throttle safety cap
DAILY_LIMIT_REACHED = "EASY_APPLY_DAILY_LIMIT_REACHED"

# ─────────────────────────── LOGGING ───────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("EasyApply")

# ╭─────────────────── EasyApplyAgent ───────────────────╮
class EasyApplyAgent:
    def __init__(self, page: Page, user_id: str = None, user_profile: dict = None):
        self.page = page
        self.user_id = user_id
        self.user_profile = user_profile or {}
        self.app_prefs = self.user_profile.get("application_preferences", {})
        self.current_job = {}
        self.collected_questions: list[dict] = []
        self._resume_uploaded = False
        self._country_not_in_list = False
        self._country_picked = False
        self._phone_filled = False
        self._location_filled = False
        self._field_attempts = {}
        self._date_tries = {}
        self._scouted_unknowns = []
        self.active_modal_sel = ".artdeco-modal"
        self._current_resume_payload = None
        self._education_has_unmatched_field = False
        self._education_delete_tries = 0
        self._resume_confirmed = False
        self.failure_reason = ""
        self.candidate_skills = self._extract_candidate_skills()
        self.page.on("filechooser", self._handle_file_chooser)

    async def _handle_file_chooser(self, file_chooser):
        """Page-wide file chooser listener to inject resume programmatically without leaking handlers"""
        try:
            payload = getattr(self, '_current_resume_payload', None)
            if payload and not getattr(self, '_resume_uploaded', False):
                log.info("📂 File chooser intercepted — injecting resume programmatically")
                await file_chooser.set_files([{
                    "name": payload["name"],
                    "mimeType": payload["mimeType"],
                    "buffer": payload["buffer"],
                }])
                self._resume_uploaded = True
                log.info("✅ Resume injected via page-wide file chooser listener")
            else:
                log.debug("📂 File chooser event ignored (no payload or already uploaded)")
        except Exception as e:
            log.error(f"File chooser interception failed: {e}")

    # ───────────────────────────────────────────────────────
    async def _mark_form(self) -> dict | None:
        """Find the Easy Apply form, ignoring other dialogs, and scope all lookups to it."""
        try:
            info = await self.page.evaluate(MARK_FORM_JS)
        except Exception as e:
            log.debug(f"Form detection failed: {e}")
            return None
        if info:
            self.active_modal_sel = FORM_SEL
        return info

    async def _read_form(self, script: str, default, *args):
        """Run one of the form-reading scripts on the marked form."""
        try:
            form = self.page.locator(FORM_SEL).first
            if not await form.count():
                return default
            return await form.evaluate(script, *args, timeout=FIELD_TIMEOUT)
        except Exception as e:
            log.debug(f"Reading the form failed: {e}")
            return default

    async def _step_changed(self, before: str, wait_s: float = 4) -> bool:
        """Did the last click move the form to another step?"""
        now = ""
        for _ in range(int(wait_s / 0.5)):
            await self._mark_form()
            now = await self._read_form(STEP_SIGNATURE_JS, "")
            if now and now != before:  # empty means the form is being redrawn
                return True
            await asyncio.sleep(0.5)
        return not now

    async def _confirm_submitted(self, wait_s: float = 12) -> bool:
        """LinkedIn either says the application was sent or closes the form."""
        gone = 0
        for _ in range(int(wait_s / 0.5)):
            for text in ("Application sent", "Your application was sent", "Application submitted"):
                if await self.page.get_by_text(text).count():
                    log.info(f"📨 LinkedIn confirmed: '{text}'")
                    return True
            info = await self._mark_form()
            gone = 0 if info and info["nav"] else gone + 1
            if gone >= 4:
                log.info("📨 The form closed after Submit, with no confirmation text seen")
                return True
            await asyncio.sleep(0.5)
        return False

    # ───────────────────────────────────────────────────────
    async def find_and_click_easy_apply(self) -> bool:
        """Better Easy Apply button detection with more selectors and retries"""
        await self.page.wait_for_load_state("domcontentloaded")
        await asyncio.sleep(2)

        # Smart dismiss of page-load blocking dialogs
        try:
            if await self._mark_form():
                log.info("⌨️ Blocking page-load dialog detected. Pressing Escape to dismiss...")
                await self.page.keyboard.press("Escape")
                await asyncio.sleep(0.5)
        except Exception as esc_e:
            log.debug(f"Smart Escape key press failed: {esc_e}")

        # Check if job is no longer accepting applications
        try:
            not_accepting = await self.page.locator('text="No longer accepting applications"').count()
            if not_accepting > 0:
                log.warning("⚠️ Job is no longer accepting applications.")
                raise Exception("NO_LONGER_ACCEPTING")
        except Exception as e:
            if str(e) == "NO_LONGER_ACCEPTING":
                raise e
            log.debug(f"Error checking for not accepting status: {e}")

        # Check if already applied (using class-free, regex-based text matching to prevent LinkedIn selector breakage)
        try:
            import re
            # Regex patterns for already applied status texts (e.g. "Applied", "Applied 3 days ago", "Application submitted")
            # This strictly excludes job titles like "Applied Scientist" or "Applied Mathematics"
            applied_pattern = re.compile(
                r'^(applied|application submitted)(\s+on\s+.*|\s+yesterday|\s+\d+\s+(day|week|month|year|hour|minute)s?\s+ago)?$',
                re.IGNORECASE
            )
            
            # Find all text elements on the page that start with "applied" or "application" (case-insensitive)
            # using Playwright's text selectors which match any element
            has_applied = False
            for text_query in ["Applied status", "Application submitted"]:
                loc = self.page.locator(f'text="{text_query}"')
                count = await loc.count()
                for i in range(count):
                    el = loc.nth(i)
                    if await el.is_visible():
                        txt = (await el.text_content() or "").strip()
                        # Verify the text matches our strict pattern and is short
                        if len(txt) < 50 and applied_pattern.match(txt):
                            log.info(f"✅ Already applied to this job in the past. Found text: '{txt}'")
                            has_applied = True
                            break
                if has_applied:
                    break
            
            if has_applied:
                raise Exception("ALREADY_APPLIED")
        except Exception as e:
            if str(e) == "ALREADY_APPLIED":
                raise e
            log.debug(f"Error checking for already applied status: {e}")

        # Scroll to top of the page before button search
        try:
            await self.page.evaluate("window.scrollTo(0, 0)")
            await asyncio.sleep(0.5)
        except:
            pass

        selectors = [
            'button[aria-label*="Easy Apply"]',
            'a[aria-label*="Easy Apply to this job"]',
            'button:has-text("Easy Apply")',
            'a[data-view-name="job-apply-button"]:has-text("Easy Apply")',
            '.jobs-apply-button--top-card button:has-text("Easy Apply")',
            '.jobs-apply-button button:has-text("Easy Apply")',
            'button:has-text("Apply"):has-text("Easy")'
        ]

        # Wait for any selector to appear first
        combined_selector = ", ".join(selectors)
        try:
            await self.page.wait_for_selector(combined_selector, timeout=10000)
        except Exception:
            log.debug("Timeout waiting for combined Easy Apply selectors")

        for selector in selectors:
            try:
                log.info(f"Trying selector: {selector}")
                await self.page.wait_for_selector(selector, timeout=5000)
                buttons = await self.page.locator(selector).all()
                log.info(f"Found {len(buttons)} buttons with selector: {selector}")

                for idx, btn in enumerate(buttons):
                    try:
                        if not await btn.is_visible() or not await btn.is_enabled():
                            continue

                        text = (await btn.text_content() or "").strip()
                        log.info(f"Button {idx+1} text: '{text}'")

                        if "easy apply" in text.lower():
                            log.info(f"Clicking Easy Apply button: '{text}'")
                            await btn.scroll_into_view_if_needed()
                            await asyncio.sleep(0.8)

                            # Multiple click strategies for anchor tags
                            click_success = False
                            
                            # Strategy 1: Click with delay and no wait
                            try:
                                await btn.click(delay=100, no_wait_after=True, timeout=3000)
                                click_success = True
                                log.info("✅ Clicked with delay")
                            except Exception as e2:
                                log.debug(f"Delay click failed: {e2}")
                            
                            # Strategy 2: JavaScript click
                            if not click_success:
                                try:
                                    await btn.evaluate("b => b.click()")
                                    click_success = True
                                    log.info("✅ Clicked with JavaScript")
                                except Exception as e3:
                                    log.debug(f"JS click failed: {e3}")
                            
                            # Strategy 3: Direct click with force
                            if not click_success:
                                try:
                                    await btn.click(force=True, timeout=3000)
                                    click_success = True
                                    log.info("✅ Clicked with force=True")
                                except Exception as e1:
                                    log.debug(f"Force click failed: {e1}")

                            if not click_success:
                                log.warning("❌ Could not click Easy Apply button")
                                continue
                            
                            # Wait longer for modal to appear after click
                            log.info("⏳ Waiting for modal to appear...")
                            await asyncio.sleep(3)

                            # --- Evidence-Based Modal Detection ---
                            app_modal_found = False
                            for attempt in range(8):
                                form = await self._mark_form()
                                if form and form["nav"]:
                                    log.info(f"✅ Application form found: {form['what']}, {form['fields']} fields")
                                    app_modal_found = True
                                    break
                                current_modal = self.page.locator(FORM_SEL).first if form else None

                                if current_modal:
                                    # We found a modal. Let's gather evidence.
                                    dlg_text = (await current_modal.text_content() or "").lower()
                                    
                                    # 1. Is it the Safety Reminder?
                                    if any(x in dlg_text for x in ["safety reminder", "research the company", "suspicious jobs", "job search safety"]):
                                        log.info("🛡️ Job search safety reminder detected. Looking for Continue applying button...")
                                        btns = await current_modal.locator('button, a, span, [role="button"]').all()
                                        for b in btns:
                                            if await b.is_visible():
                                                b_text = (await b.text_content() or "").strip().lower()
                                                b_href = ""
                                                try:
                                                    b_href = (await b.get_attribute("href") or "").lower()
                                                except:
                                                    pass
                                                
                                                if "continue" in b_text or "/apply" in b_href:
                                                    log.info(f"🎯 Clicking button on safety reminder (text: '{b_text}', href: '{b_href}')")
                                                    try:
                                                        await b.click()
                                                    except:
                                                        await b.evaluate("b => b.click()")
                                                    
                                                    # Actively wait for it to disappear
                                                    for _ in range(5):
                                                        if not await current_modal.is_visible():
                                                            break
                                                        await asyncio.sleep(0.5)
                                                    break
                                        await asyncio.sleep(1)
                                        continue # Go to next attempt to find the REAL modal
                                    
                                    # 2. Is it a LinkedIn Easy Apply Limit Modal?
                                    if any(x in dlg_text for x in ["you reached today's easy apply limit", "reached today's limit", "easy apply limit"]):
                                        log.warning("🚨 LinkedIn Easy Apply Daily Limit reached modal detected!")
                                        raise Exception(DAILY_LIMIT_REACHED)

                                    # 3. Is it a Stale Success/Confirmation Dialog?
                                    if any(x in dlg_text for x in ["application submitted", "you've applied", "application sent", "applied to"]):
                                        log.info("🎉 Previous application success dialog detected. Dismissing...")
                                        close_btn = current_modal.locator('button[aria-label="Dismiss"]').first
                                        if not await close_btn.is_visible():
                                            close_btn = current_modal.locator('button:has-text("Close")').first
                                        if await close_btn.is_visible():
                                            try:
                                                await close_btn.click()
                                            except:
                                                await close_btn.evaluate("b => b.click()")
                                            await asyncio.sleep(1)
                                        continue # Go to next attempt to find the REAL modal

                                    # 3. Is it an Intermediate Resume/Unsubmitted Dialog?
                                    is_intermediate = False
                                    btns = await current_modal.locator('button').all()
                                    target_btn = None
                                    for b in btns:
                                        if await b.is_visible() and await b.is_enabled():
                                            b_text = (await b.text_content() or "").strip().lower()
                                            # Avoid matching "upload resume" or "upload file" buttons as intermediate continue buttons
                                            if any(x == b_text for x in ["continue", "resume", "start new"]) or ("resume" in b_text and "upload" not in b_text and "file" not in b_text):
                                                is_intermediate = True
                                                target_btn = b
                                                break
                                    
                                    if is_intermediate and target_btn:
                                        log.info("🕵️ Intermediate dialog detected. Checking buttons...")
                                        b_text = (await target_btn.text_content() or "").strip().lower()
                                        log.info(f"🎯 Clicking intermediate dialog button: '{b_text}'")
                                        try:
                                            await target_btn.click()
                                        except:
                                            await target_btn.evaluate("b => b.click()")
                                        for _ in range(5):
                                            if not await current_modal.is_visible():
                                                break
                                            await asyncio.sleep(0.5)
                                        await asyncio.sleep(1)
                                        continue # Go to next attempt
                                        
                                    # 4. No Next/Submit button yet: give a slow form time to load
                                    if attempt < 3:
                                        await asyncio.sleep(1.5)
                                        continue

                                    # 5. Is it the actual Application Modal?
                                    # We default to True as long as it's not a safety reminder or intermediate resume dialog,
                                    # ensuring high resilience against dynamic copy updates on LinkedIn.
                                    log.info("✅ Verified Application Modal (assumed valid as not a safety/resume intermediate dialog)")
                                    app_modal_found = True
                                    break
                                
                                await asyncio.sleep(2)
                                
                            if not app_modal_found:
                                log.warning("❌ Application Modal did not appear or could not be verified.")
                                continue
                            
                            return True

                    except Exception as e:
                        if str(e) == DAILY_LIMIT_REACHED:
                            raise
                        log.debug(f"Error with button {idx}: {e}")
                        continue

            except PlaywrightTimeoutError:
                log.debug(f"No elements found for selector: {selector}")
                continue
            except Exception as e:
                if str(e) == DAILY_LIMIT_REACHED:
                    raise
                log.debug(f"Error with selector {selector}: {e}")
                continue

        log.warning("❌ No Easy Apply button found with any selector")
        return False

    # ───────────────────────────────────────────────────────
    async def _scroll_modal_bottom(self):
        await self._read_form(
            """
            modal => {
                const walker = document.createTreeWalker(modal, NodeFilter.SHOW_ELEMENT);
                let box = null;
                while (walker.nextNode()) {
                    const el = walker.currentNode;
                    const st = getComputedStyle(el);
                    if ((st.overflowY === 'auto' || st.overflowY === 'scroll') &&
                        el.scrollHeight > el.clientHeight + 4) {
                        box = el;
                    }
                }
                (box || modal).scrollTop = (box || modal).scrollHeight;
            }
            """, None
        )
        await asyncio.sleep(0.4)

    async def _handle_location_autocomplete(self, input_element, location_text: str):
        """Handle LinkedIn's autocomplete location dropdown with NO external clicking"""
        try:
            # Clear the field completely first
            await input_element.click()
            await asyncio.sleep(0.2)
            
            # Multiple clearing attempts
            for _ in range(3):
                await input_element.press("Control+A")
                await asyncio.sleep(0.1)
                await input_element.press("Delete")
                await asyncio.sleep(0.1)
                await input_element.press("Backspace")
                await asyncio.sleep(0.1)
            
            # Verify field is empty
            current_val = await input_element.input_value()
            if current_val.strip():
                log.info(f"Field still has content: '{current_val}', force clearing...")
                await input_element.fill("")
                await asyncio.sleep(0.2)

            # Type just the city name to trigger dropdown
            city_only = location_text.split(",")[0].strip()
            log.info(f"Typing city: {city_only}")
            
            # Type character by character to ensure it's registered
            await input_element.press("Control+A")
            await asyncio.sleep(0.1)
            await input_element.press("Delete")
            await asyncio.sleep(0.1)
            await input_element.press("Backspace")
            await asyncio.sleep(0.1)

            for char in city_only:
                await input_element.type(char, delay=100)
            
            await asyncio.sleep(0.5)

            # Look for suggestion dropdown
            suggestion_selectors = [
                'div.basic-typeahead__triggered-content div[role="option"]',
                '.basic-typeahead__triggered-content li',
                '[role="listbox"] [role="option"]',
                '[role="listbox"] li',
                '.typeahead-results li',
                '.typeahead-dropdown li',
                '[role="option"]',
                '.dropdown-menu li',
                '.suggestions li',
                '.autocomplete-results li'
            ]

            suggestion_found = False
            for selector in suggestion_selectors:
                try:
                    # Wait for suggestions to appear
                    await self.page.wait_for_selector(selector, timeout=2500)
                    suggestions = await self.page.locator(selector).all()
                    
                    if suggestions:
                        log.info(f"Found {len(suggestions)} location suggestions")
                        
                        # Click the first suggestion automatically
                        first_suggestion = suggestions[0]
                        suggestion_text = await first_suggestion.text_content()
                        log.info(f"Auto-selecting first suggestion: {suggestion_text}")
                        
                        # Scroll suggestion into view if needed
                        await first_suggestion.scroll_into_view_if_needed()
                        await first_suggestion.click()
                        await asyncio.sleep(0.8)
                        
                        # Verify the selection worked
                        final_value = await input_element.input_value()
                        log.info(f"Location selected: {final_value}")
                        
                        suggestion_found = True
                        break
                        
                except Exception:
                    continue

            if not suggestion_found:
                # Keyboard typeahead selection fallback (ArrowDown + Enter)
                try:
                    await input_element.press("ArrowDown")
                    await asyncio.sleep(0.3)
                    await input_element.press("Enter")
                    await asyncio.sleep(0.5)
                    final_value = await input_element.input_value()
                    if final_value and len(final_value.strip()) > 2:
                        suggestion_found = True
                        log.info(f"Keyboard selected typeahead suggestion: {final_value}")
                except Exception:
                    pass

            if not suggestion_found:
                # If no suggestions found, just press Tab to move to next field
                log.info("No suggestions dropdown found, pressing Tab to continue")
                await self.page.keyboard.press("Tab")
                await asyncio.sleep(0.5)

            return suggestion_found

            return True

        except Exception as e:
            log.debug(f"Location autocomplete error: {e}")
            return False

    async def _dismiss_overlays(self):
        """Dismiss any open dropdowns or overlays that might block buttons"""
        try:
            # Press Escape to close any open dropdowns
            await self.page.keyboard.press("Escape")
            await asyncio.sleep(0.3)
            
            # Click on a neutral area to dismiss overlays
            try:
                # Try to click on modal background
                await self.page.click(self.active_modal_sel, timeout=1000)
            except:
                # Fallback: click on body
                await self.page.click("body", timeout=1000)
            
            await asyncio.sleep(0.5)
            
        except Exception as e:
            log.debug(f"Error dismissing overlays: {e}")

# ───────────────────────────────────────────────────────
    async def _force_upload_resume(self, payload: FilePayload):
        """More aggressive resume upload - tries everything on every step"""
        if getattr(self, '_resume_uploaded', False):
            return

        log.info("🔍 Searching for resume upload...")

        # Strategy 1: Find ANY file input and try it
        try:
            all_file_inputs = await self.page.locator("input[type='file']").all()
            log.info(f"Found {len(all_file_inputs)} file inputs total")

            for fi in all_file_inputs:
                try:
                    is_visible = await fi.is_visible()
                    input_id = await fi.get_attribute("id") or ""
                    input_name = await fi.get_attribute("name") or ""

                    log.info(f"File input: visible={is_visible}, id='{input_id}', name='{input_name}'")

                    # Skip cover letter inputs
                    if any(word in (input_id + input_name).lower() for word in ["cover", "letter"]):
                        log.info("⏭️ Skipping cover letter input")
                        continue

                    # Try to upload regardless of visibility
                    for upload_attempt in range(2):
                        try:
                            await fi.set_input_files(payload, timeout=3000)
                            log.info("📎 ✅ Resume uploaded successfully!")
                            self._resume_uploaded = True
                            await asyncio.sleep(2) # let LinkedIn process
                            return
                        except Exception as up_e:
                            if upload_attempt == 1:
                                log.warning("⚠️ Resume upload failed twice, moving on anyway.")
                                self._resume_uploaded = True
                                return
                            log.warning("⚠️ Resume upload failed, retrying...")
                            await asyncio.sleep(1)

                except Exception as e:
                    log.debug(f"File input attempt failed: {e}")
                    continue

        except Exception as e:
            log.debug(f"File input search failed: {e}")

        # Strategy 2: Look for 'Upload resume' buttons that trigger file choosers
        if not getattr(self, '_resume_uploaded', False):
            try:
                upload_buttons = await self.page.locator(
                    f"{self.active_modal_sel} button:has-text('Upload'), "
                    f"{self.active_modal_sel} button[aria-label*='upload' i], "
                    f"{self.active_modal_sel} [data-test-upload-button]"
                ).all()
                
                for btn in upload_buttons:
                    try:
                        if not await btn.is_visible() or not await btn.is_enabled():
                            continue
                        btn_name = f"{await btn.text_content() or ''} {await btn.get_attribute('aria-label') or ''}".lower()
                        if "cover" in btn_name or "photo" in btn_name:
                            continue
                        
                        log.info(f"Clicking upload button: {(await btn.text_content() or '').strip()}")
                        await btn.click(timeout=3000)
                        await asyncio.sleep(2) # Give filechooser time to be intercepted
                        
                        if getattr(self, '_resume_uploaded', False):
                            return
                    except Exception as btn_e:
                        log.debug(f"Upload button click failed: {btn_e}")
                        
            except Exception as strat2_e:
                log.debug(f"Strategy 2 search failed: {strat2_e}")

        log.debug("No resume upload found this step - will try next step")

    # ───────────────────────────────────────────────────────
    def _extract_candidate_skills(self) -> list[str]:
        """Dynamically build candidate skills database from candidate profile (zero hardcoding)"""
        profile = getattr(self, "user_profile", {}) or {}
        raw_skills = []
        for key in ["tech_stacks", "tools", "sure_skills", "additional_skills", "keywords"]:
            val = profile.get(key)
            if isinstance(val, list):
                raw_skills.extend(val)
            elif isinstance(val, str) and val.strip():
                raw_skills.extend([s.strip() for s in val.split(",") if s.strip()])

        # Also pull from global KNOWN_TECHNOLOGIES if populated
        raw_skills.extend(KNOWN_TECHNOLOGIES)

        skills = set()
        for s in raw_skills:
            clean = str(s).lower().strip()
            if not clean or len(clean) < 2:
                continue
            skills.add(clean)

            # Safe alias expansion ONLY for skills candidate actually possesses
            if clean in ("react", "reactjs", "react.js"):
                skills.update(["react", "reactjs", "react.js"])
            elif clean in ("node", "nodejs", "node.js"):
                skills.update(["node", "nodejs", "node.js"])
            elif clean in ("next", "nextjs", "next.js"):
                skills.update(["next", "nextjs", "next.js"])
            elif clean in ("vue", "vuejs", "vue.js"):
                skills.update(["vue", "vuejs", "vue.js"])
            elif clean in ("express", "expressjs", "express.js"):
                skills.update(["express", "expressjs", "express.js"])
            elif clean in ("postgres", "postgresql"):
                skills.update(["postgres", "postgresql", "sql"])
            elif clean in ("mongo", "mongodb"):
                skills.update(["mongo", "mongodb"])
            elif clean in ("k8s", "kubernetes"):
                skills.update(["k8s", "kubernetes"])
            elif clean in ("golang", "go"):
                skills.update(["golang", "go"])
            elif clean in ("aws", "amazon web services"):
                skills.update(["aws", "amazon web services"])
            elif clean in ("gcp", "google cloud", "google cloud platform"):
                skills.update(["gcp", "google cloud", "google cloud platform"])
            elif clean in ("tailwind", "tailwindcss"):
                skills.update(["tailwind", "tailwindcss"])
            elif clean in ("ts", "typescript"):
                skills.update(["typescript"])
            elif clean in ("js", "javascript"):
                skills.update(["javascript"])
            elif clean in ("rest", "restful", "rest api", "rest apis", "api", "apis"):
                skills.update(["rest", "restful", "rest api", "rest apis", "api", "apis"])

        return list(skills)

    def _get_tech_experience(self, question_text: str) -> str | None:
        """Check if question contains known technologies or specific skill queries from candidate's profile"""
        q = question_text.lower()
        import math

        exp_prefs = self.app_prefs.get("experience", {})
        # Hands-on experience applies to all specific technologies and skills
        hands_on = str(exp_prefs.get("hands_on_years") or MY_HANDS_ON_EXPERIENCE or MY_KNOWN_TECH_EXPERIENCE or "1")

        candidate_techs = getattr(self, "candidate_skills", None)
        if not candidate_techs:
            candidate_techs = self._extract_candidate_skills()
            self.candidate_skills = candidate_techs

        for tech in candidate_techs:
            pattern = r'(?:\b|_)' + re.escape(tech) + r'(?:\b|_)'
            if re.search(pattern, q):
                log.info(f"🔧 Found candidate skill '{tech}' in question: applying hands-on experience '{hands_on}'")
                try:
                    val = float(hands_on)
                    return "0" if val < 1 else str(int(math.floor(val)))
                except Exception:
                    return str(hands_on)

        return None

    def _get_experience_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """2-Way Experience Classifier: Distinguish formal corporate tenure from practical hands-on experience, and specific tech from general experience"""
        q = question_text.lower()
        import math

        # Fresher & Early-Career Questions
        if any(word in q for word in ["are you a fresher", "fresher", "recent graduate", "is this your first job", "entry level candidate"]):
            exp_prefs = self.app_prefs.get("experience", {})
            emp_yrs = float(exp_prefs.get("employment_years") or MY_EMPLOYMENT_EXPERIENCE or 0.0)
            if emp_yrs <= 1.0:
                return "Yes"
            else:
                return "No"

        # Check if question relates to experience
        if not any(word in q for word in [
            "experience", "years", "work experience", "total experience",
            "years of experience", "how many years", "experience do you have",
            "years have you worked", "years working", "programming experience",
            "development experience", "software experience", "coding experience"
        ]):
            return None

        # 1. First, check if question specifically mentions a candidate skill
        tech_exp = self._get_tech_experience(question_text)
        if tech_exp is not None:
            return tech_exp

        # 2. Check if question specifically asks for corporate/employer/company tenure (strict tenure questions)
        is_corporate_tenure = any(word in q for word in [
            "company tenure", "corporate tenure", "employer tenure", "full-time corporate",
            "corporate experience", "company experience", "payroll", "employed at a company",
            "years of corporate", "years in a company"
        ])
        if is_corporate_tenure:
            exp_prefs = self.app_prefs.get("experience", {})
            emp = str(exp_prefs.get("employment_years") or MY_EMPLOYMENT_EXPERIENCE or "0")
            try:
                val = float(emp)
                return "0" if val < 1 else str(int(math.floor(val)))
            except Exception:
                return str(emp)

        # 3. Check if question asks for overall / total / general experience
        is_general_experience = any(phrase in q for phrase in [
            "total experience", "total years", "overall experience", "cumulative experience",
            "aggregate experience", "total work experience", "total professional experience",
            "years in the industry", "years in industry", "overall work", "total software",
            "software development experience", "software engineering experience", "programming experience",
            "coding experience", "development experience", "it experience", "professional experience",
            "how many years of total", "how many total years"
        ]) or ("total" in q and "experience" in q) or ("overall" in q and "experience" in q)

        if is_general_experience:
            exp_prefs = self.app_prefs.get("experience", {})
            hands_on_yrs = str(exp_prefs.get("hands_on_years") or MY_HANDS_ON_EXPERIENCE or MY_KNOWN_TECH_EXPERIENCE or "1")
            try:
                val = float(hands_on_yrs)
                return "0" if val < 1 else str(int(math.floor(val)))
            except Exception:
                return str(hands_on_yrs)

        # 4. Check if question is asking for experience with a specific skill/tech that the candidate does NOT possess
        is_specific_skill_query = any(phrase in q for phrase in [
            "with ", "in ", "using ", "knowledge of ", "skills in ", "hands-on with", "hands on with"
        ]) or "/" in q

        if is_specific_skill_query:
            log.info(f"❓ Specific skill queried but not found in candidate profile: returning '0'")
            return "0"

        # 5. Default fallback for unclassified general experience questions
        exp_prefs = self.app_prefs.get("experience", {})
        hands_on_yrs = str(exp_prefs.get("hands_on_years") or MY_HANDS_ON_EXPERIENCE or MY_KNOWN_TECH_EXPERIENCE or "1")
        try:
            val = float(hands_on_yrs)
            return "0" if val < 1 else str(int(math.floor(val)))
        except Exception:
            return str(hands_on_yrs)

    def _get_work_auth_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """Work authorization & Visa Sponsorship evaluation matching target_countries preferences"""
        q = question_text.lower()
        
        is_auth_q = any(w in q for w in [
            "authorized", "authorised", "authorization", "authorisation",
            "right to work", "work permit", "eligible to work", "legally eligible",
            "legal right", "legally authorized", "permit to work"
        ])
        is_sponsor_q = any(w in q for w in [
            "sponsor", "sponsorship", "require sponsorship", "need sponsorship",
            "visa sponsorship", "future sponsorship", "require a visa"
        ])
        is_citizen_q = any(w in q for w in [
            "citizenship", "citizen of", "nationality", "passport"
        ])
        
        if not (is_auth_q or is_sponsor_q or is_citizen_q):
            return None

        auth_prefs = self.app_prefs.get("work_authorization", {})
        citizenship = auth_prefs.get("citizenship") or MY_CURRENT_COUNTRY or "India"
        target_countries = auth_prefs.get("target_countries", [])
        
        if is_citizen_q:
            if field_type in ["radio", "select"]:
                for c_entry in target_countries:
                    c_name = c_entry.get("country", "").lower()
                    if c_name and c_name in q:
                        return "Yes" if c_name == citizenship.lower() else "No"
            return citizenship

        matched_country_entry = None
        
        # 1. Match country directly from question text
        for c_entry in target_countries:
            c_name = c_entry.get("country", "").lower()
            if c_name and c_name in q:
                matched_country_entry = c_entry
                break
            if c_name in ["united states", "usa", "us"] and any(x in q.split() for x in ["us", "usa", "u.s.", "u.s.a."]):
                matched_country_entry = c_entry
                break
            if c_name in ["united kingdom", "uk"] and any(x in q.split() for x in ["uk", "u.k."]):
                matched_country_entry = c_entry
                break

        # 2. Match from current job location/country
        if not matched_country_entry and self.current_job:
            job_loc = str(self.current_job.get("location", "")).lower()
            job_country = str(self.current_job.get("country", "")).lower()
            for c_entry in target_countries:
                c_name = c_entry.get("country", "").lower()
                if c_name and (c_name in job_loc or c_name in job_country):
                    matched_country_entry = c_entry
                    break

        # 3. Match from citizenship country
        if not matched_country_entry:
            for c_entry in target_countries:
                if c_entry.get("country", "").lower() == citizenship.lower():
                    matched_country_entry = c_entry
                    break

        if matched_country_entry:
            can_work = matched_country_entry.get("can_work_without_sponsorship", True)
            needs_sponsor = matched_country_entry.get("needs_sponsorship_now_or_future", False)
            
            if is_sponsor_q:
                return "Yes" if needs_sponsor else "No"
            if is_auth_q:
                return "Yes" if can_work else "No"

        # Fallback comparison against citizenship
        if citizenship.lower() in q:
            if is_sponsor_q:
                return "No"
            if is_auth_q:
                return "Yes"

        if is_sponsor_q:
            return "No"
        if is_auth_q:
            return "Yes"
            
        return None

    def _get_compensation_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """Compensation answering from user application preferences"""
        q = question_text.lower()
        comp = self.app_prefs.get("compensation", {})
        
        is_package_word = "package" in q and not any(
            non_sal in q for non_sal in ("release-package", "release package", "software package", "code package", "npm package", "python package")
        )
        is_salary_q = is_package_word or any(w in q for w in [
            "salary", "ctc", "compensation", "pay", "wage",
            "remuneration", "fixed component", "annual base", "ectc"
        ])
        
        if not is_salary_q or field_type == "radio":
            return None

        is_current = any(w in q for w in ["current", "present", "existing", "currently drawing"])
        is_expected = any(w in q for w in ["expected", "expect", "desired", "target", "ectc", "expectation", "aspiring"])
        is_min = any(w in q for w in ["minimum", "min", "lowest", "bottom"])
        is_max = any(w in q for w in ["maximum", "max", "highest", "upper"])

        exp_amount = str(
            comp.get("expected_salary") or 
            comp.get("expected_amount") or 
            MY_EXPECTED_CTC
        )
        period = comp.get("period", "yearly")
        is_prefer_not_to_say = (
            comp.get("prefer_not_to_say_current") is True or 
            comp.get("current_salary_mode") == "prefer_not_to_say"
        )
        curr_amount = str(comp.get("current_salary") or comp.get("current_amount") or MY_CURRENT_CTC or "0")
        min_amount = str(comp.get("salary_range_min") or comp.get("min_amount") or "")
        max_amount = str(comp.get("salary_range_max") or comp.get("max_amount") or "")

        asks_monthly = any(w in q for w in ["per month", "monthly", "month", "/month", "/mo", "/m"])
        asks_annual = any(w in q for w in ["per annum", "per year", "annual", "annually", "/year", "/yr", "lpa", "ctc", "/y"])
        asks_lpa = any(w in q for w in ["in lpa", "in lakh", "lpa", "in lakhs"])

        def adjust_for_period(amt_str: str) -> str:
            try:
                val = float(amt_str)
                if asks_monthly and period in ["yearly", "per_year"]:
                    val = val / 12.0
                elif asks_annual and period in ["monthly", "per_month"]:
                    val = val * 12.0
                if asks_lpa and val >= 100000:
                    val = val / 100000.0
                    return f"{val:.1f}".rstrip("0").rstrip(".")
                return str(int(round(val)))
            except Exception:
                return amt_str

        if is_current:
            if is_prefer_not_to_say:
                if field_type == "number":
                    return "0"
                return "Prefer not to say"
            return adjust_for_period(curr_amount)

        if is_expected:
            if is_min and min_amount:
                return adjust_for_period(min_amount)
            if is_max and max_amount:
                return adjust_for_period(max_amount)
            if exp_amount and exp_amount != "0":
                return adjust_for_period(exp_amount)
            return "Negotiable" if field_type != "number" else "0"

        # Default salary
        if exp_amount and exp_amount != "0":
            return adjust_for_period(exp_amount)
        return "Negotiable" if field_type != "number" else "0"

    def _get_availability_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """Notice period and availability from application preferences"""
        q = question_text.lower()
        # Motivational/open-ended essay questions ("Why are you interested in joining...") are not notice-period queries
        if any(m in q for m in ("why do you", "why are you", "why would you", "interested in join", "excite", "motivat")):
            return None
        if field_type == "text" and asks_joining_date(question_text):
            return joining_date(self.app_prefs.get("availability"), MY_NOTICE_PERIOD).isoformat()
        if not asks_availability(question_text):
            return None

        avail = self.app_prefs.get("availability", {})
        days = notice_days(avail, MY_NOTICE_PERIOD)

        # Serving notice period question (Yes / No)
        if any(w in q for w in ["serving your notice", "serving notice", "serving a notice", "on notice period", "on notice"]):
            return "No"  # having a notice period doesn't mean they have resigned, and the profile doesn't say

        # Immediate joiner question (Yes / No)
        if any(w in q for w in ["immediate joiner", "join immediately", "start immediately", "available immediately"]):
            return "Yes" if days == 0 else "No"

        # Calendar date-picker dropdowns (e.g. Education/Experience Start/End Month/Year)
        # must never be treated as job-joining availability questions.
        if any(tok in q for tok in ("- month", "- year", "end date", "graduation date")) or q.strip() in (
            "month", "year", "start month", "start year", "end month", "end year"
        ):
            return None

        # Specific date question
        if any(w in q for w in ["start date", "earliest start date", "date can you start", "date you can start", "which date"]):
            return joining_date(avail, MY_NOTICE_PERIOD).isoformat()

        # Numeric or days/weeks/months question (skip for binary radio buttons so Groq evaluates "within N days?")
        if field_type != "radio" and (field_type == "number" or any(x in q for x in ["days", "weeks", "months", "how many", "number"])):
            if "month" in q:
                months = round(days / 30)
                return str(max(1 if days > 0 else 0, months))
            if "week" in q:
                weeks = round(days / 7)
                return str(max(1 if days > 0 else 0, weeks))
            return str(days)

        # Binary capability / deadline questions framed as radio ("Can you join ... within 30 days?")
        # should go to Groq with candidate location/notice_period/work_style rather than returning "Immediate".
        if field_type == "radio" and any(k in q for k in ("within ", "can you", "able to", "if selected", "on-site", "onsite")):
            return None

        # Radio or select dropdown
        if days == 0:
            return "Immediate"
        elif days <= 15:
            return "15 days"
        elif days <= 30:
            return "30 days"
        elif days <= 60:
            return "60 days"
        else:
            return f"{max(days, 90)} days"

    def _get_demographics_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """Demographic questions (Gender, Disability, Veteran) answering"""
        q = question_text.lower()
        demo = self.app_prefs.get("demographics", {})
        
        # Gender
        if any(w in q for w in ["gender", "sex", "how do you identify", "pronouns"]):
            val = demo.get("gender", "prefer_not_to_say")
            if val == "male":
                return "Male"
            elif val == "female":
                return "Female"
            elif val == "non_binary":
                return "Non-Binary"
            return "Prefer not to say"

        # Disability
        if any(w in q for w in ["disability", "disabled", "handicap", "physical impairment"]):
            val = demo.get("disability_status", "prefer_not_to_say")
            if val == "yes":
                return "Yes"
            elif val == "no":
                return "No"
            return "Prefer not to say"

        # Veteran
        if any(w in q for w in ["veteran", "military", "armed forces", "active duty"]):
            val = demo.get("veteran_status", "prefer_not_to_say")
            if val == "yes":
                return "Yes"
            elif val == "no":
                return "No"
            return "Prefer not to say"

        return None

    def _get_work_style_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """Work style, relocation and work mode preferences"""
        q = question_text.lower()
        style = self.app_prefs.get("work_style", {})

        # Relocation
        if any(w in q for w in ["relocate", "relocation", "willing to relocate", "willing to move", "open to relocation", "comfortable relocating"]):
            willing = style.get("willing_to_relocate", True)
            if isinstance(willing, str):
                return "Yes" if willing.lower() in ["yes", "true"] else "No"
            return "Yes" if willing else "No"

        # Remote work
        if any(w in q for w in ["remote", "work from home", "wfh", "telecommute", "virtual"]):
            modes = style.get("preferred_work_modes", ["remote", "hybrid", "onsite"])
            return "Yes" if "remote" in modes else "No"

        # Hybrid
        if "hybrid" in q:
            modes = style.get("preferred_work_modes", ["remote", "hybrid", "onsite"])
            return "Yes" if "hybrid" in modes else "No"

        # Onsite / in-office (normalize hyphenated "on-site"; if onsite allowed, defer city/deadline radios to Groq)
        q_work = q.replace("on-site", "onsite").replace("on site", "onsite")
        if any(w in q_work for w in ["onsite", "in-person", "in office", "office location"]):
            modes = style.get("preferred_work_modes", ["remote", "hybrid", "onsite"])
            if "onsite" not in modes:
                return "No"
            if field_type == "radio" and any(ctx in q_work for ctx in ("walk in", "walk-in", "commut", "within ", "location", "role in ", "relocat")):
                return None
            return "Yes"

        # Preferred locations
        if any(w in q for w in ["preferred location", "desired location", "preferred cities", "target location"]):
            pref_loc = style.get("preferred_locations")
            if pref_loc:
                return pref_loc

        return None

    def _get_referral_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """Referral questions: Safeguards against employee referral traps, defaults to LinkedIn source"""
        q = question_text.lower()
        if any(word in q for word in [
            "referred", "referral", "reference", "recommended", "suggest",
            "how did you hear", "source", "came to know", "where did you hear",
            "how were you referred"
        ]):
            # 1. Critical Safeguard: If asked about employee referral, ALWAYS answer 'No'
            # Answering 'Yes' triggers blocking required fields (employee ID, corporate email)
            if any(w in q for w in [
                "referred by", "employee referral", "internal referral", "know someone",
                "current employee", "referred by an employee", "referral by"
            ]):
                return "No"

            # 2. Source questions: 'LinkedIn' is truthful and expected for LinkedIn Easy Apply
            return "LinkedIn"
        return None

    def _get_domain_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """Target domain, industry and role preferences answering"""
        q = question_text.lower()

        is_domain_q = any(w in q for w in [
            "domain", "industry", "sector", "field of interest", "preferred domain",
            "target domain", "industry experience", "target industry", "specialization"
        ])
        is_role_q = any(w in q for w in [
            "target role", "target position", "functional area", "preferred role",
            "desired role", "role interested in"
        ])

        if not (is_domain_q or is_role_q):
            return None

        td_prefs = self.app_prefs.get("target_domain", {})
        domains = list(td_prefs.get("domains") or [])
        custom = td_prefs.get("custom_domains", "")
        if custom:
            domains.extend([c.strip() for c in custom.split(",") if c.strip()])
        target_roles = list(td_prefs.get("target_roles") or [])

        if is_role_q:
            if target_roles:
                return ", ".join(target_roles[:2])
            return "Software Engineer, Full Stack"

        if is_domain_q:
            if domains:
                return ", ".join(domains[:2])
            return "Software / Technology"

        return None

    # ───────────────────────────────────────────────────────
    _RADIO_SAFE_VALUES = {
        "yes", "no", "prefer not to say", "i do not wish to answer",
        "male", "female", "non-binary",
        "immediate", "15 days", "30 days", "60 days", "90 days",
    }

    @classmethod
    def _is_radio_safe_answer(cls, ans: str) -> bool:
        low = str(ans).strip().lower()
        if not low:
            return False
        if low in cls._RADIO_SAFE_VALUES:
            return True
        # Reject pure numbers, URLs, postal codes, or city/country leaks so Scout Mode routes them to Groq.
        if low.startswith("http") or re.fullmatch(r"\d+(\.\d+)?", low):
            return False
        return False

    def _get_smart_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """Smart answering with field-type safety so radio inputs only receive valid choice answers."""
        q = question_text.lower()
        log.debug(f"Question : '{q}' (type={field_type})")

        ans = self._evaluate_smart_answer(question_text, field_type)
        if ans is None:
            return None
        if field_type == "radio" and not self._is_radio_safe_answer(ans):
            return None
        return ans

    def _evaluate_smart_answer(self, question_text: str, field_type: str = "text") -> str | None:
        """Evaluate rule-based answers from user application preferences and profile defaults."""
        q = question_text.lower()

        # ── 1. Work Authorization & Sponsorship ──
        auth_ans = self._get_work_auth_answer(question_text, field_type)
        if auth_ans is not None:
            return auth_ans

        # ── 2. Compensation & Salary ──
        comp_ans = self._get_compensation_answer(question_text, field_type)
        if comp_ans is not None:
            return comp_ans

        # ── 3. Availability & Notice Period ──
        avail_ans = self._get_availability_answer(question_text, field_type)
        if avail_ans is not None:
            return avail_ans

        # ── 4. Work Style & Relocation ──
        style_ans = self._get_work_style_answer(question_text, field_type)
        if style_ans is not None:
            return style_ans

        # ── 5. Demographics ──
        demo_ans = self._get_demographics_answer(question_text, field_type)
        if demo_ans is not None:
            return demo_ans

        # ── 6. Referral Source ──
        ref_ans = self._get_referral_answer(question_text, field_type)
        if ref_ans is not None:
            return ref_ans

        # ── 7. Target Domain & Roles ──
        domain_ans = self._get_domain_answer(question_text, field_type)
        if domain_ans is not None:
            return domain_ans

        # ── 8. Experience & Technology (2-Way Experience) ──
        exp_ans = self._get_experience_answer(question_text, field_type)
        if exp_ans is not None:
            return exp_ans

        # ── 8. Marketing / Policy / Follow Checkboxes ──
        if any(word in q for word in [
            "follow ", "stay up to date", "newsletter",
            "future opportunities", "similar jobs", "terms of service",
            "privacy policy", "terms and conditions", "i agree",
            "consent to", "receive updates", "communication",
            "sms", "text message"
        ]):
            return "Yes"

        # ── 9. URL / Social Links ──
        if any(word in q for word in ["github", "git profile", "github url"]):
            return MY_GITHUB_URL or "https://github.com"
        if any(word in q for word in ["portfolio", "personal website", "personal site", "blog", "portfolio url"]):
            return MY_PORTFOLIO_URL or "https://budumurusaran.vercel.app"
        if any(word in q for word in ["linkedin", "linkedin profile", "linkedin url"]):
            return MY_LINKEDIN_URL or "https://www.linkedin.com/in/budumurusaran"
        if any(word in q for word in ["website", "url", "link", "profile link"]):
            return MY_PORTFOLIO_URL or MY_LINKEDIN_URL or "https://www.linkedin.com"

        # ── 10. Education Questions ──
        if any(word in q for word in ["school", "university", "college", "institution"]):
            if MY_EDUCATION and isinstance(MY_EDUCATION, list) and len(MY_EDUCATION) > 0:
                first_edu = MY_EDUCATION[0]
                if isinstance(first_edu, dict) and first_edu.get("school"):
                    return first_edu["school"]
            return None

        if any(word in q for word in ["degree", "graduation", "highest level of education", "education level"]):
            if MY_EDUCATION and isinstance(MY_EDUCATION, list) and len(MY_EDUCATION) > 0:
                first_edu = MY_EDUCATION[0]
                if isinstance(first_edu, dict) and first_edu.get("degree"):
                    return first_edu["degree"]
            return "Bachelor's Degree"

        if any(word in q for word in ["discipline", "major", "field of study", "branch", "specialization"]):
            if MY_EDUCATION and isinstance(MY_EDUCATION, list) and len(MY_EDUCATION) > 0:
                first_edu = MY_EDUCATION[0]
                if isinstance(first_edu, dict) and first_edu.get("discipline"):
                    return first_edu["discipline"]
            return "Computer Science & Engineering"

        # ── 11. Location/Geography Questions ──
        if any(word in q for word in [
            "city", "location", "where do you live", "current location",
            "currently reside", "based in", "located in", "hometown",
            "which city", "your location", "residing", "domicile"
        ]):
            if any(word in q for word in ["city", "which city", "current city"]):
                return MY_CURRENT_CITY or "Hyderabad"
            elif any(word in q for word in ["state", "province"]):
                return MY_CURRENT_STATE or "Andhra Pradesh"
            else:
                return MY_FULL_LOCATION or "Hyderabad, Andhra Pradesh"

        # ── 12. Zip/Postal Code Questions ──
        if any(word in q for word in ["zip", "postal code", "pincode", "pin code"]):
            return "500001"

        # ── 13. Country Questions ──
        if any(word in q for word in [
            "country", "which country", "current country", "nationality",
            "citizen", "citizenship", "passport", "from which country"
        ]):
            return MY_CURRENT_COUNTRY

        if "middle name" in q:
            return ""

        # Default answers - return None so Groq AI evaluates unknown questions
        if field_type == "text":
            if any(word in q for word in ["how many", "number", "count"]):
                tech_exp = self._get_tech_experience(question_text)
                return tech_exp if tech_exp is not None else None
            return None
        return None

    def _get_fallback_guess(self, question_text: str, field_type: str = "text") -> str:
        """Fallback guesswork for when the Groq API hits rate limits or fails"""
        q = question_text.lower()
        
        # Relocation questions
        if any(word in q for word in [
            "relocate", "relocation", "willing to relocate", "move", "willing to move",
            "open to relocation", "comfortable relocating"
        ]):
            willing = self.app_prefs.get("work_style", {}).get("willing_to_relocate", "yes")
            return "Yes" if str(willing).lower() == "yes" else "No"

        # Education questions
        if any(word in q for word in [
            "degree", "graduation", "education", "university", "college", "graduate",
            "bachelor", "master", "qualification", "educational background"
        ]):
            if field_type in ["radio", "select"]:
                return "Bachelor's Degree"
            return "Bachelor's Degree in Computer Science"

        # Skills/Certification questions
        if any(word in q for word in [
            "certification", "certified", "certificate", "skills", "skill",
            "proficient", "familiar", "knowledge"
        ]):
            return "Yes"

        # Availability questions
        if any(word in q for word in [
            "available", "availability", "free", "can you", "able to", "willing",
            "ready", "open to", "interested"
        ]):
            return "Yes"

        # Travel questions
        if any(word in q for word in [
            "travel", "travelling", "business travel", "willing to travel",
            "comfortable with travel"
        ]):
            return "Yes"

        # Remote work questions
        if any(word in q for word in [
            "remote", "work from home", "wfh", "telecommute", "virtual"
        ]):
            modes = self.app_prefs.get("work_style", {}).get("preferred_work_modes", ["remote", "hybrid", "onsite"])
            return "Yes" if "remote" in modes else "No"

        # Cover letter or additional info
        if any(word in q for word in [
            "cover letter", "additional", "why", "motivation", "tell us",
            "describe", "explain", "reason", "additional information"
        ]):
            hands_on = self.app_prefs.get("experience", {}).get("hands_on_years", "1")
            return f"I am a passionate software engineer with {hands_on} years of hands-on project and engineering experience, eager to contribute to your team and drive impact."

        # Default fallback answers
        if field_type == "text":
            if any(word in q for word in ["how many", "number", "count", "years", "experience"]):
                hands_on = self.app_prefs.get("experience", {}).get("hands_on_years", "0")
                return str(hands_on)
            return "Yes"
        return "Yes"

    # ───────────────────────────────────────────────────────
    async def _get_question_text(self, element) -> str:
        """Extract clean question text from element, keeping grouped date dropdowns distinct."""
        try:
            tag_name = ""
            placeholder_opt = ""
            try:
                meta = await element.evaluate("""el => {
                    const tag = (el.tagName || '').toUpperCase();
                    let firstOpt = '';
                    if (tag === 'SELECT' && el.options && el.options.length > 0) {
                        firstOpt = (el.options[0].text || '').trim();
                    }
                    let group = '';
                    if (el.type === 'radio' || el.getAttribute('role') === 'radio') {
                        // A radio's own label is an option ("Yes"); the question belongs to its group
                        const box = el.closest('fieldset, [role="radiogroup"]');
                        const ids = (box?.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean);
                        group = (box?.querySelector('legend')?.textContent
                            || ids.map(id => el.getRootNode().querySelector('#' + CSS.escape(id))?.textContent || '').join(' ')
                            || box?.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
                    }
                    return { tag, firstOpt, group };
                }""")
                tag_name = meta.get("tag", "")
                placeholder_opt = meta.get("firstOpt", "")
                if meta.get("group"):
                    return meta["group"]
            except Exception:
                pass

            methods = [
                lambda: element.get_attribute("aria-label"),
                lambda: self._get_aria_labelledby_text(element),
                lambda: self._get_label_text(element),
                lambda: element.get_attribute("placeholder"),
                lambda: self._get_legend_or_fieldset_text(element),
                lambda: self._get_parent_text(element)
            ]

            extracted = ""
            for method in methods:
                try:
                    text = await method()
                    # "dd/mm/yyyy" says how to write the answer, not what is asked
                    if text and text.strip() and not re.fullmatch(r"[dmy]+([\s/.-]+[dmy]+)+", text.strip(), re.I):
                        extracted = text.strip()
                        break
                except Exception:
                    continue

            if extracted:
                if tag_name == "SELECT":
                    opt_low = placeholder_opt.lower()
                    ext_low = extracted.lower()
                    is_generic_part = ext_low in ("month", "year", "day")
                    is_group_only = ext_low in ("start date", "end date", "from", "to", "dates attended")
                    if is_generic_part:
                        group_title = await self._get_legend_or_fieldset_text(element)
                        if group_title and group_title.strip().lower() != ext_low:
                            return f"{group_title.strip()} - {extracted}"
                    elif is_group_only and opt_low in ("month", "year", "day"):
                        return f"{extracted} - {placeholder_opt}"
                return extracted

        except Exception:
            pass

        return "Unknown question"

    async def _get_aria_labelledby_text(self, element) -> str:
        """Resolve space-separated aria-labelledby IDs into readable label text."""
        try:
            return await element.evaluate("""el => {
                const ids = (el.getAttribute('aria-labelledby') || '').trim().split(/\\s+/).filter(Boolean);
                const parts = ids.map(id => el.getRootNode().querySelector('#' + CSS.escape(id))?.textContent?.trim() || '').filter(Boolean);
                return parts.join(' ').trim();
            }""")
        except Exception:
            return ""

    async def _get_label_text(self, element):
        """Get associated label text"""
        element_id = await element.get_attribute("id")
        if element_id:
            label_elem = self.page.locator(f'label[for="{element_id}"]').first
            if await label_elem.count():
                txt = (await label_elem.text_content() or "").strip()
                if txt and (await label_elem.is_visible() or txt.lower() not in ("", "select")):
                    return txt
        return ""

    async def _get_legend_or_fieldset_text(self, element):
        """Extract question text from enclosing fieldset legend or preceding heading/label"""
        try:
            return await element.evaluate("""
                el => {
                    const fieldset = el.closest('fieldset');
                    if (fieldset) {
                        const legend = fieldset.querySelector('legend');
                        if (legend && legend.textContent.trim()) {
                            return legend.textContent.trim();
                        }
                        let prev = fieldset.previousElementSibling;
                        if (prev && prev.textContent.trim()) {
                            return prev.textContent.trim();
                        }
                    }
                    const dateWrap = el.closest('[data-test-date-dropdown], .fb-date-range__select, .jobs-easy-apply-form-section__grouping');
                    if (dateWrap) {
                        const heading = dateWrap.querySelector('legend, label, h3, h4, span[aria-hidden="false"]');
                        if (heading && !heading.contains(el) && heading.textContent.trim()) {
                            return heading.textContent.trim();
                        }
                    }
                    return '';
                }
            """)
        except Exception:
            return ""

    async def _get_parent_text(self, element):
        """Get clean text from parent elements without swallowing <select>/<option> dumps."""
        return await element.evaluate("""
            el => {
                let parent = el.parentElement;
                while (parent && parent !== document.body) {
                    const clone = parent.cloneNode(true);
                    clone.querySelectorAll('select, option, script, style, [role="alert"], .artdeco-inline-feedback--error')
                         .forEach(node => node.remove());
                    const text = clone.textContent;
                    if (text && text.trim().length > 2) {
                        const lines = text.trim().split('\\n').map(l => l.trim()).filter(Boolean);
                        for (const line of lines) {
                            if (line.includes('?') || line.length > 3) {
                                return line.substring(0, 200);
                            }
                        }
                    }
                    parent = parent.parentElement;
                }
                return '';
            }
        """)

    # ───────────────────────────────────────────────────────
    async def _select_aria_combobox_option(self, root, smart_lower: str, is_edu_field: bool) -> bool:
        """Open a custom ARIA [role='combobox'] popup and click the best matching [role='option']."""
        try:
            await root.click(timeout=1500)
            await asyncio.sleep(0.2)

            listbox_id = (await root.get_attribute("aria-controls") or await root.get_attribute("aria-owns") or "").strip()
            options_loc = (
                self.page.locator(f'[id="{listbox_id}"] [role="option"]')
                if listbox_id
                else self.page.locator(f"{self.active_modal_sel} [role='option']")
            )
            option_els = (await options_loc.all())[:50]
            if not option_els:
                option_els = (await self.page.locator("[role='option']:visible").all())[:50]

            items = []
            for opt in option_els:
                try:
                    if not await opt.is_visible():
                        continue
                    txt = (await opt.text_content() or "").strip().lower()
                    if txt:
                        items.append((opt, txt))
                except Exception:
                    continue

            if smart_lower:
                for opt, txt in items:
                    if smart_lower == txt:
                        await opt.click(timeout=1500)
                        log.info(f"✅ Selected ARIA combobox exact option '{txt}'")
                        return True
                for opt, txt in items:
                    if smart_lower in txt or (len(txt) > 3 and txt in smart_lower):
                        await opt.click(timeout=1500)
                        log.info(f"✅ Selected ARIA combobox partial option '{txt}'")
                        return True

            if is_edu_field:
                self._education_has_unmatched_field = True
                await self.page.keyboard.press("Escape")
                return False

            for opt, txt in items:
                if "select" not in txt and txt not in ("--", "choose"):
                    await opt.click(timeout=1500)
                    log.info(f"⚠️ ARIA combobox fallback selected '{txt}'")
                    return True

            await self.page.keyboard.press("Escape")
        except Exception as e:
            log.debug(f"ARIA combobox handling error: {e}")
        return False

    async def _manual_india_select(self, select_element, options):
        """Manually scan options for India"""
        for i, option in enumerate(options):
            try:
                text = (await option.text_content() or "").lower()
                value = (await option.get_attribute("value") or "").lower()

                if any(india_word in (text + value) for india_word in ["india", "ind", "in"]):
                    await select_element.select_option(index=i)
                    return True
            except Exception:
                continue
        return False

    async def _handle_save_dialog(self):
        """Handle the 'Save this application?' dialog that appears"""
        try:
            # Check for save dialog
            dialog_selectors = [
                'div:has-text("Save this application?")',
                '[role="dialog"]:has-text("Save this application")',
                f"{self.active_modal_sel}:has-text('Save this application')"
            ]
            
            for selector in dialog_selectors:
                try:
                    if await self.page.locator(selector).is_visible():
                        log.info("🚨 Save dialog detected - clicking Discard")
                        
                        # Click Discard button
                        discard_btn = self.page.locator('button:has-text("Discard")').first
                        if await discard_btn.is_visible():
                            await discard_btn.click()
                            await asyncio.sleep(1)
                            log.info("✅ Clicked Discard on save dialog")
                            return True
                        break
                except:
                    continue
                    
        except Exception as e:
            log.debug(f"Error handling save dialog: {e}")
        
        return False

    async def _handle_stuck_education_cards(self) -> bool:
        """
        Detects if an education card in the active modal is incomplete/unmatched
        (e.g., School*, Degree*, Discipline* showing 'Select an option' or 'This field is required'),
        and clicks 'Delete education' plus the secondary confirmation popup ('Delete' / 'Confirm')
        to unblock application submission.
        """
        if self._education_delete_tries >= 2:
            return False
        try:
            cards = await self._read_form(MARK_BAD_EDUCATION_JS, [])
            if not cards:
                return False

            bad = [c["index"] for c in cards
                   if c["missing"] or (c["school"] and not same_school(c["school"], MY_EDUCATION))]
            if not bad and self._education_has_unmatched_field:
                bad = [cards[-1]["index"]]
            if not bad:
                return False

            self._education_delete_tries += 1
            log.info(f"🎓 {len(bad)} of {len(cards)} education cards are incomplete or not the candidate's. Deleting them...")
            deleted_any = False
            del_buttons = [self.page.locator(f"{FORM_SEL} [data-hh-edu='{i}']").first for i in reversed(bad)]

            for btn in del_buttons:
                try:
                    await btn.scroll_into_view_if_needed()
                    await asyncio.sleep(0.3)
                    try:
                        await btn.click(timeout=3000)
                    except Exception:
                        await btn.evaluate("el => el.click()")

                    log.info("🗑️ Clicked 'Delete education' button")
                    await asyncio.sleep(1.0)

                    # 3. Handle secondary confirmation popup ("Are you sure you want to delete...?")
                    confirm_selectors = [
                        "dialog[open] button:has-text('Delete')",
                        "div[role='dialog'] button:has-text('Delete')",
                        "div[role='alertdialog'] button:has-text('Delete')",
                        ".artdeco-modal button:has-text('Delete')",
                        "button[data-control-name='delete_education']",
                        "button:has-text('Confirm')",
                        "button:has-text('Yes, delete')",
                        "button:has-text('Discard')"
                    ]

                    for c_sel in confirm_selectors:
                        try:
                            c_btns = await self.page.locator(c_sel).all()
                            for cb in c_btns:
                                if await cb.is_visible():
                                    cb_txt = (await cb.text_content() or "").strip()
                                    if "delete education" not in cb_txt.lower():
                                        await cb.click()
                                        log.info(f"✅ Confirmed deletion popup by clicking: '{cb_txt}'")
                                        await asyncio.sleep(1.0)
                                        deleted_any = True
                                        break
                            if deleted_any:
                                break
                        except Exception:
                            continue

                    # Some forms remove the card at once, without asking
                    left = await self.page.locator(f"{FORM_SEL} button:has-text('Delete education')").count()
                    if left < len(cards):
                        deleted_any = True

                except Exception as del_e:
                    log.debug(f"Error clicking delete education button: {del_e}")

            if deleted_any:
                self._education_has_unmatched_field = False
                log.info("✨ Education card successfully deleted and confirmed; form blockers removed.")
                await asyncio.sleep(0.5)
                return True

        except Exception as e:
            log.debug(f"Error in _handle_stuck_education_cards: {e}")
        return False

    @staticmethod
    def _radio_option_matches(smart_answer: str, lbl_txt: str, value_attr: str) -> bool:
        """Match a candidate answer against a radio option label/value without false substring hits."""
        ans = (smart_answer or "").strip().lower()
        lbl = (lbl_txt or "").strip().lower()
        val = (value_attr or "").strip().lower()
        if not ans:
            return False
        if ans in (lbl, val):
            return True
        if ans == "yes" and (
            lbl == "yes" or lbl.startswith("yes") or "true" in val
            or ("agree" in lbl and "disagree" not in lbl)
        ):
            return True
        if ans == "no" and (
            lbl == "no" or lbl.startswith("no") or "false" in val or "disagree" in lbl
        ):
            return True
        if len(ans) >= 2 and (ans in lbl or ans in val):
            return True
        if len(ans) == 1:
            tokens = set(re.findall(r"[a-z0-9]+", f"{lbl} {val}"))
            return ans in tokens
        return False

    @staticmethod
    def _is_positive_radio_option(lbl_txt: str, value_attr: str) -> bool:
        """Whole-token check for positive/Yes radio options so 'Hybrid' or 'Python' never matches 'y'."""
        lbl = (lbl_txt or "").strip().lower()
        val = (value_attr or "").strip().lower()
        if lbl.startswith("yes"):
            return True
        tokens = set(re.findall(r"[a-z0-9]+", f"{val} {lbl}"))
        return bool(tokens & {"yes", "true", "y", "1"})

    @staticmethod
    def _unknown_key(item) -> tuple[str, str]:
        """Return a stable (question, field_type) key for string or metadata dict unknowns."""
        if isinstance(item, dict):
            return (str(item.get("question") or "").strip(), str(item.get("field_type") or "text").strip().lower())
        return (str(item or "").strip(), "text")

    def _is_scouted_unknown(self, question: str) -> bool:
        q_norm = question.strip()
        for item in self._scouted_unknowns:
            q_item, _ = self._unknown_key(item)
            if q_item == q_norm:
                return True
        return False

    @staticmethod
    def _cache_key(question: str, field_type: str = "text") -> str:
        ft = (field_type or "text").strip().lower()
        return f"{ft}::{question}"

    @staticmethod
    def _is_answer_compatible_with_type(ans: str, field_type: str) -> bool:
        """Guard legacy untyped cache entries against cross-type reuse (e.g. radio 'Yes' -> number input)."""
        low = str(ans).strip().lower()
        ft = (field_type or "text").strip().lower()
        if not low:
            return False
        if ft == "number":
            return bool(re.search(r"\d", low)) and low not in ("yes", "no")
        if ft == "radio":
            if low.startswith("http"):
                return False
            if re.fullmatch(r"\d+", low) and int(low) > 100:
                return False
            return len(low) <= 60
        return True

    async def _ask_groq_batch(self, questions: list) -> dict:
        """Batch ask Groq for unknown questions with field type & options metadata, caching by type."""
        if not questions:
            return {}

        normalized_items = []
        for idx, raw_item in enumerate(questions):
            if isinstance(raw_item, dict):
                q_text = str(raw_item.get("question") or "").strip()
                f_type = str(raw_item.get("field_type") or "text").strip().lower()
                opts = [str(o).strip() for o in (raw_item.get("options") or []) if str(o).strip()]
            else:
                q_text = str(raw_item or "").strip()
                f_type = "text"
                opts = []
            if not q_text:
                continue
            entry = {"id": str(idx), "question": q_text, "field_type": f_type}
            if opts:
                entry["options"] = opts
            normalized_items.append(entry)

        if not normalized_items:
            return {}

        log.info(f"🧠 Asking Groq for {len(normalized_items)} unknown questions...")

        # Prune cached_answers from user_profile to keep prompt tokens lean
        clean_profile = {k: v for k, v in self.user_profile.items() if k != "cached_answers"}

        prompt = f"""
You are an expert AI filling out a job application for this user.
Answer the following questions based strictly on the user profile below.
Each entry includes "id", "question", "field_type" ("radio", "select", "number", or "text"), and optionally "options".
Return ONLY a valid JSON object mapping each entry's "id" string (e.g. "0", "1") to its answer string.

ANSWERING GUIDELINES:
1. Respect "field_type" and "options" strictly:
   - If "options" is provided ("radio" or "select"), return STRICTLY one exact option string from "options".
   - If "field_type" is "radio" and no options are listed, return strictly "Yes" or "No".
   - If "field_type" is "number", return a single numeric string (e.g. "2" not "2 years").
2. Work Authorization & Visa Sponsorship:
   - Check candidate's application_preferences.work_authorization (citizenship and target_countries).
   - Match the country the job or question refers to against target_countries.
   - If candidate specified can_work_without_sponsorship: true for that country, answer "Yes" to authorization and "No" to requiring sponsorship.
   - If candidate specified can_work_without_sponsorship: false, answer "No" to authorization and "Yes" to requiring sponsorship.
3. Experience (2-Way Experience Policy):
   - Check candidate's application_preferences.experience.
   - If question asks about corporate/organization/company/employer tenure, use employment_years (e.g. "0" for freshers).
   - If question asks about hands-on coding, projects, or specific technologies (Python, React, AWS, etc.), use hands_on_years.
   - For fresher/recent graduate questions: if employment_years is "0" or <= 1, answer "Yes".
4. Compensation:
   - Check candidate's application_preferences.compensation.
   - If current salary mode is prefer_not_to_say, return "Negotiable" (or "0" if field_type is "number").
   - For expected salary questions, compare against expected_amount if "field_type" is "radio" (answer "Yes"/"No" based on candidate expectations), or return expected_amount for text/number fields.
5. Availability & Notice Period:
   - Check candidate's application_preferences.availability.
   - notice_period is the candidate's notice ("Immediate" = 0 days). Never state a shorter one.
6. Work Style & Relocation:
   - Check candidate's application_preferences.work_style (location, willing_to_relocate, preferred_work_modes).
   - Compare walk-in/onsite city requirements against candidate location and willing_to_relocate honestly.
7. Demographics (Gender, Disability, Veteran Status):
   - Check candidate's application_preferences.demographics.
   - If "prefer_not_to_say", answer "Prefer not to say" or "I do not wish to answer".
8. Criminal Background & Disciplinary History:
   - The candidate has a completely clean background with no criminal history, no felony or misdemeanor convictions, and no disciplinary actions.
   - Pay critical attention to linguistic polarity and double negatives:
     * "Have you been convicted of a crime / felony?": "No"
     * "Do you certify that you have NO criminal record / are free of convictions?": "Yes"
     * "Are you willing to undergo background checks and drug screenings?": "Yes"
     * "Are you subject to any non-compete agreements?": "No"
9. Social Profiles & Links:
   - For GitHub/Portfolio/LinkedIn URL text fields, return the URL from profile.links; for "Can you provide..." binary questions, return "Yes" if link exists.
10. Education & Degrees:
   - Return candidate's education[0] details when asked, or pick the closest choice in "options".
11. Do NOT ask to confirm user details or output conversational text. Output ONLY valid JSON keyed by "id".

User Profile:
{json.dumps(clean_profile, indent=2)}

Questions:
{json.dumps(normalized_items, indent=2)}
"""
        id_map = {item["id"]: item for item in normalized_items}
        try:
            completion = await asyncio.to_thread(
                client.chat.completions.create,
                model="openai/gpt-oss-120b",
                messages=[
                    {"role": "system", "content": "You are a helpful assistant that outputs only valid JSON."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,
                response_format={"type": "json_object"}
            )
            
            # Log token usage metrics with distinct identifier
            if hasattr(completion, 'usage') and completion.usage:
                p_tok = getattr(completion.usage, 'prompt_tokens', 0)
                c_tok = getattr(completion.usage, 'completion_tokens', 0)
                t_tok = getattr(completion.usage, 'total_tokens', 0)
                log.info(f"📊 [GROQ_TOKEN_METRICS] Questions: {len(normalized_items)} | Prompt Tokens: {p_tok} | Completion Tokens: {c_tok} | Total Tokens: {t_tok}")

            response_text = completion.choices[0].message.content
            raw_answers = json.loads(response_text)

            new_answers = {}
            typed_updates = {}
            for raw_k, raw_v in raw_answers.items():
                key_str = str(raw_k).strip()
                ans_str = str(raw_v).strip()
                if key_str in id_map:
                    item = id_map[key_str]
                    q_text, f_type = item["question"], item["field_type"]
                else:
                    q_text = key_str
                    matched_item = next((it for it in normalized_items if it["question"] == q_text), None)
                    f_type = matched_item["field_type"] if matched_item else "text"

                if self._is_polluted_cache_key(q_text):
                    continue
                new_answers[q_text] = ans_str
                typed_updates[self._cache_key(q_text, f_type)] = ans_str
            
            # Update cache in memory using typed keys ("radio::...", "number::...", etc.)
            if "cached_answers" not in self.user_profile:
                self.user_profile["cached_answers"] = {}

            self.user_profile["cached_answers"].update(typed_updates)
            
            # Persist cache to DB immediately to avoid data loss
            if self.user_id:
                try:
                    from config import supabase
                    # Use the email column as requested by user
                    existing = supabase.table("User").select("user_data").eq("email", self.user_id).single().execute()
                    current_data = existing.data.get("user_data") or {}
                    current_data["cached_answers"] = self._sanitize_cached_answers(self.user_profile["cached_answers"])
                    supabase.table("User").update({"user_data": current_data}).eq("email", self.user_id).execute()
                    log.info(f"💾 Incremental cache persisted to Supabase for {self.user_id}")
                except Exception as e:
                    log.warning(f"Incremental cache save failed: {e}")
            # Supabase is updated once at the end of the entire pipeline.
            return new_answers
            
        except Exception as e:
            log.error(f"Groq API error or rate limit hit: {e}. Using fallback guesswork.")
            fallback_answers = {}
            for item in normalized_items:
                q_text, f_type = item["question"], item["field_type"]
                fallback_answers[q_text] = self._get_fallback_guess(q_text, f_type)
                
            # Do NOT persist fallback/dummy answers into cache or DB so we can retry Groq later when rate limit resets
            return fallback_answers

    @staticmethod
    def _is_polluted_cache_key(key: str) -> bool:
        """Detect concatenated <select> option dumps (e.g. 'MonthJanuaryFebruary...', 'Year20362035...')."""
        if not isinstance(key, str) or not key.strip():
            return True
        bare = key.split("::", 1)[1] if "::" in key else key
        low = bare.strip().lower()
        if low in ("search", "search linkedin"):  # LinkedIn's own search box, never a form question
            return True
        if any(sig in low for sig in ("januaryfebruary", "februarymarch", "20362035", "202620252024", "202520242023")):
            return True
        if not low.startswith("http") and re.search(r"\S{45,}", low):
            return True
        return len(low) > 350

    @classmethod
    def _sanitize_cached_answers(cls, cached: dict | None) -> dict:
        if not isinstance(cached, dict):
            return {}
        return {
            k: v for k, v in cached.items()
            if isinstance(k, str) and not cls._is_polluted_cache_key(k)
        }

    def _normalize_q(self, text: str) -> str:
        if not text: return ""
        cleaned = re.sub(r'[\*\?:,\n\r\t]', ' ', text.lower())
        return " ".join(cleaned.split())

    def _find_in_cache(self, question: str, cached: dict, field_type: str = "text") -> str | None:
        if not cached or self._is_polluted_cache_key(question):
            return None
        ft = (field_type or "text").strip().lower()
        typed_k = self._cache_key(question, ft)
        if typed_k in cached:
            return str(cached[typed_k])

        norm_q = self._normalize_q(question)
        # 1. Exact/fuzzy match against same-type keys first
        for c_k, c_v in cached.items():
            if not isinstance(c_k, str) or "::" not in c_k or self._is_polluted_cache_key(c_k):
                continue
            c_ft, bare_q = c_k.split("::", 1)
            if c_ft.strip().lower() != ft:
                continue
            norm_ck = self._normalize_q(bare_q)
            if norm_q == norm_ck or (len(norm_q) > 10 and (norm_ck in norm_q or norm_q in norm_ck)):
                return str(c_v)

        # 2. Backward-compatible fallback for legacy untyped keys only if answer fits field_type
        if question in cached and self._is_answer_compatible_with_type(str(cached[question]), ft):
            return str(cached[question])

        for c_k, c_v in cached.items():
            if not isinstance(c_k, str) or "::" in c_k or self._is_polluted_cache_key(c_k):
                continue
            val_str = str(c_v)
            if not self._is_answer_compatible_with_type(val_str, ft):
                continue
            norm_ck = self._normalize_q(c_k)
            if norm_q == norm_ck or (len(norm_q) > 10 and (norm_ck in norm_q or norm_q in norm_ck)):
                return val_str
        return None

    def _get_cached_or_smart_answer(self, question: str, field_type: str = "text") -> str:
        # 1. Regex check
        ans = self._get_smart_answer(question, field_type)
        if ans is not None:
            return ans
            
        # 2. Cache check (typed + legacy compatibility)
        cached = self.user_profile.get("cached_answers", {})
        cached_val = self._find_in_cache(question, cached, field_type=field_type)
        if cached_val is not None:
            log.info(f"🧠 Retrieved '{question}' from cache")
            return cached_val
            
        # 3. Last resort fallback
        if field_type in ("text", "number"):
            if any(word in question.lower() for word in ["how many", "number", "count", "years", "experience"]):
                hands_on = self.app_prefs.get("experience", {}).get("hands_on_years") or MY_HANDS_ON_EXPERIENCE or "1"
                return str(hands_on)
            return "Yes"
        return "Yes"



    async def fill_and_submit_modal(self, user: dict, resume_payload: FilePayload | None, max_steps: int = 15) -> bool:
        """Fill in the form step by step and submit it. No single field may hold up the run."""
        self.page.set_default_timeout(FIELD_TIMEOUT)
        try:
            return await self._run_wizard(user, resume_payload, max_steps)
        finally:
            self.page.set_default_timeout(30_000)

    async def _run_wizard(
    self,
    user: dict,
    resume_payload: FilePayload | None,
    max_steps: int = 15,
    ) -> bool:
        stuck_clicks = 0

        async def safe_click_modal_button():
            """Safely click Next/Submit buttons within modal only"""
            button_selectors = [
                # Most specific selectors first
                "button[aria-label='Submit application']:not([disabled])",
                "button[aria-label='Review your application']:not([disabled])",
                "button[aria-label*='Continue to next step']:not([disabled])",
                "button[aria-label*='Continue applying']:not([disabled])",
                "button[aria-label*='Save and continue']:not([disabled])",
                
                # Text-based selectors with exact matches
                f"{self.active_modal_sel} button:has-text('Submit application'):not([disabled])",
                f"{self.active_modal_sel} button:has-text('Review'):not([disabled])",
                f"{self.active_modal_sel} button:has-text('Next'):not([disabled])",
                f"{self.active_modal_sel} button:has-text('Continue'):not([disabled])",
                f"{self.active_modal_sel} button:has-text('Save'):not([disabled])",
                
                # Fallback to primary buttons only
                f"{self.active_modal_sel} button.artdeco-button--primary:not([disabled])",
                
                # UN-SCOPED Fallbacks (highly resilient to LinkedIn UI changes)
                "footer button:has-text('Submit application'):not([disabled])",
                "footer button:has-text('Review'):not([disabled])",
                "footer button:has-text('Next'):not([disabled])",
                "footer button:has-text('Continue'):not([disabled])",
                "footer button:has-text('Save'):not([disabled])",
                "button:has-text('Submit application'):not([disabled])",
                "button:has-text('Review'):not([disabled])",
                "button:has-text('Next'):not([disabled])",
                "button:has-text('Continue'):not([disabled])",
                "button:has-text('Save'):not([disabled])"
            ]
            
            # Efficiently wait for the DOM to settle and at least one button to attach
            combined_selector = ", ".join(button_selectors)
            try:
                await self.page.wait_for_selector(combined_selector, state="attached", timeout=7000)
                await asyncio.sleep(0.3) # Tiny buffer for render animations
            except Exception:
                log.debug("Timeout waiting for combined button selector.")
            
            for attempt in range(4):
                for selector in button_selectors:
                    try:
                        buttons = await self.page.locator(selector).all()
                        
                        for btn in buttons:
                            # Fix 4: scroll first, then check visibility
                            await btn.scroll_into_view_if_needed()
                            await asyncio.sleep(0.5)

                            if not await btn.is_visible():
                                continue
                            
                            # Fix 5: Get actual inner text
                            try:
                                label = (await btn.evaluate("el => el.innerText") or "").strip()
                            except:
                                label = (await btn.text_content() or "").strip()
                            
                            label_lower = label.lower()
                            
                            # Sequential check as requested
                            if not any(x in label_lower for x in ["submit", "review", "next", "continue", "apply", "finish", "done", "save"]):
                                continue
                                
                            if "save" in label_lower and "application" in label_lower:
                                log.debug("Skipping 'Save this application' discard button")
                                continue
                            
                            # Skip if text is exactly "Save" (not "Save and continue")
                            if label_lower.strip() == "save":
                                log.debug("Skipping standalone 'Save' button (job bookmark, not form action)")
                                continue
                            
                            # Skip if the text is too long (likely grabbed dialog content)
                            if len(label) > 50:
                                log.debug(f"Skipping - text too long: {label[:50]}...")
                                continue
                            
                            # Skip if text contains unwanted content
                            if any(x in label_lower for x in ["dialog content", "current value", "additional questions", "application powered"]):
                                log.debug(f"Skipping - contains dialog content")
                                continue
                            
                            log.info(f"➡️ Found button: '{label}' with selector: {selector}")
                            
                            # ── SCOUT MODE: End of form detection ──
                            if any(x in label_lower for x in ["review", "submit", "finish", "done", "apply"]):
                                if self._scouted_unknowns:
                                    pass # removed local import
                                    log.info(f"🕵️ Scout Mode: Reached end of form ({label}). Deferring job to get answers for {len(self._scouted_unknowns)} questions.")
                                    raise Exception(f"DEFER_JOB:{json.dumps(self._scouted_unknowns)}")
                            
                            log.info(f"➡️ Clicking: '{label}'")
                            
                            try:
                                await btn.click(timeout=5000)
                            except:
                                await btn.evaluate("el => el.click()")
                            
                            await asyncio.sleep(2)
                            return label_lower, True
                    except Exception as e:
                        if str(e).startswith("DEFER_JOB:"):
                            raise e
                        log.debug(f"Error with selector {selector}: {e}")
                        continue
                        
                if attempt < 3:
                    # If button wasn't clickable, check if stuck education card is blocking validation
                    await self._handle_stuck_education_cards()
                    delay = float(attempt + 1)
                    log.info(f"⏳ Retry {attempt+1}/3: Waiting {delay}s for buttons to settle...")
                    await asyncio.sleep(delay)
            
            log.warning("⚠️ No valid Next/Submit/Review/Save button found after waiting")
            return "", False

        for step in range(max_steps):
            log.info(f"🔄 Wizard step {step + 1}")
            
            # Find the form again: LinkedIn may have redrawn it
            form = None
            for _ in range(6):
                form = await self._mark_form()
                if form and form["nav"]:
                    break
                await asyncio.sleep(0.5)
            if form:
                log.info(f"📝 Form: {form['what']}, {form['fields']} fields")
            else:
                log.warning("⚠️ Application form not found on this step")

            # Check for save dialog at start of each step
            await self._handle_save_dialog()

            # Dismiss overlay dialogs if multiple dialogs are visible (e.g. intermediate confirmation popup)
            try:
                if form and form["overlay"]:
                    overlay = self.page.locator(OVERLAY_SEL).first
                    log.info("🚨 Multiple dialogs detected. Handling overlay dialog...")
                    btns = await overlay.locator('button').all()
                    for b in btns:
                        if await b.is_visible() and await b.is_enabled():
                            b_text = (await b.text_content() or "").strip().lower()
                            if any(x in b_text for x in ["continue", "resume", "start new", "keep", "yes", "confirm"]):
                                log.info(f"🎯 Clicking button in overlay dialog: '{b_text}'")
                                await b.click()
                                await asyncio.sleep(1.5)
                                break
            except Exception as overlay_e:
                log.debug(f"Error handling multi-dialog overlay: {overlay_e}")

            # GLOBAL FILE CHOOSER INTERCEPTOR
            # Safely blocks OS dialogs triggered by hidden buttons
            if resume_payload:
                self._current_resume_payload = resume_payload
                    
            # Try to upload resume directly via hidden inputs
            if resume_payload and not self._resume_uploaded:
                await self._force_upload_resume(resume_payload)
            if self._resume_uploaded and not self._resume_confirmed:
                state = await self._read_form(SELECT_RESUME_JS, "no list", resume_payload["name"] if resume_payload else RESUME_FILENAME)
                if state in ("selected", "switched"):
                    self._resume_confirmed = True
                    log.info(f"📎 Uploaded resume is the one selected ({state})")
                elif state == "not listed":
                    log.warning("⚠️ The uploaded resume is not in LinkedIn's resume list")

            # --- PASS 1: PRE-SCAN & BATCH UNKNOWNS TO GROQ ---
            try:
                all_inputs = await self.page.locator(
                    f"{self.active_modal_sel} select, "
                    f"{self.active_modal_sel} [role='combobox'], "
                    f"{self.active_modal_sel} input[type='text'], "
                    f"{self.active_modal_sel} input[type='number'], "
                    f"{self.active_modal_sel} input[type='email'], "
                    f"{self.active_modal_sel} input[type='tel'], "
                    f"{self.active_modal_sel} input:not([type]), "
                    f"{self.active_modal_sel} textarea, "
                    f"{self.active_modal_sel} input[type='radio'], "
                    f"{self.active_modal_sel} input[type='checkbox'], "
                    f"{self.active_modal_sel} [role='radio']"
                ).all()
                
                unknowns_to_batch = []
                seen_pass1_keys = set()
                seen_scouted_keys = {self._unknown_key(x) for x in self._scouted_unknowns}
                for inp in all_inputs:
                    inp_type = (await inp.get_attribute("type") or "").lower()
                    if inp_type == "checkbox":
                        continue
                    role_attr = (await inp.get_attribute("role") or "").lower()
                    is_choice = inp_type == "radio" or role_attr == "radio"
                    if is_choice and await inp.evaluate("""el => {
                        const box = el.closest('fieldset, [role="radiogroup"]');
                        const all = box ? Array.from(box.querySelectorAll('input[type="radio"], [role="radio"]'))
                            : Array.from(el.getRootNode().querySelectorAll('input[type="radio"]')).filter(r => r.name === el.name);
                        return all.some(r => r.checked || r.getAttribute('aria-checked') === 'true');
                    }"""):
                        continue  # already answered
                    if inp_type in ("tel", "email"):
                        continue  # filled from the profile below
                    if is_choice or await inp.is_visible():
                        q_text = await self._get_question_text(inp)
                        if q_text and q_text != "Unknown question":
                            # Prevent filenames (like resumes) from being treated as questions
                            q_lower = q_text.lower()
                            if ".pdf" in q_lower or ".doc" in q_lower:
                                continue
                            if not is_choice and ("phone number" in q_lower or "mobile phone" in q_lower):
                                continue

                            meta = await inp.evaluate("""el => {
                                const tag = (el.tagName || '').toLowerCase();
                                const role = (el.getAttribute('role') || '').toLowerCase();
                                const im = (el.getAttribute('inputmode') || '').toLowerCase();
                                let opts = [];
                                if (tag === 'select') {
                                    const allOpts = Array.from(el.options || []).map(o => (o.text || '').trim()).filter(Boolean);
                                    const filtered = allOpts.filter(t => !['select', 'select an option', 'choose', 'please make a selection', '--'].includes(t.toLowerCase()));
                                    if (filtered.length <= 60) opts = filtered.slice(0, 30);
                                } else if ((el.type || '').toLowerCase() === 'radio' || role === 'radio') {
                                    const grp = el.closest('[role="radiogroup"], fieldset');
                                    const radios = grp ? Array.from(grp.querySelectorAll('input[type="radio"], [role="radio"]')) : [el];
                                    const seen = new Set();
                                    for (const r of radios) {
                                        let txt = '';
                                        if (r.id) {
                                            const lb = r.getRootNode().querySelector(`label[for="${CSS.escape(r.id)}"]`);
                                            if (lb) txt = (lb.textContent || '').trim();
                                        }
                                        if (!txt) {
                                            const row = r.closest('div');
                                            if (row) txt = (row.textContent || '').trim();
                                        }
                                        if (txt && !seen.has(txt)) {
                                            seen.add(txt);
                                            opts.push(txt);
                                        }
                                        if (opts.length >= 15) break;
                                    }
                                }
                                return { tag, role, im, opts };
                            }""")
                            if is_choice:
                                f_type = "radio"
                            elif meta["tag"] == "select" or meta["role"] == "combobox":
                                f_type = "select"
                            elif inp_type == "number" or meta["im"] in ("numeric", "decimal"):
                                f_type = "number"
                            else:
                                f_type = "text"

                            item_key = (q_text, f_type)
                            if item_key in seen_pass1_keys:
                                continue
                            seen_pass1_keys.add(item_key)

                            if self._get_smart_answer(q_text, f_type) is None:
                                cached = self.user_profile.get("cached_answers", {})
                                if self._find_in_cache(q_text, cached, field_type=f_type) is None and item_key not in seen_scouted_keys:
                                    unknown_item = {"question": q_text, "field_type": f_type, "options": meta["opts"]}
                                    unknowns_to_batch.append(unknown_item)
                                    seen_scouted_keys.add(item_key)
                
                if unknowns_to_batch:
                    # Scout mode: Add to tracked unknowns instead of immediately deferring
                    existing_keys = {self._unknown_key(x) for x in self._scouted_unknowns}
                    for u in unknowns_to_batch:
                        uk = self._unknown_key(u)
                        if uk not in existing_keys:
                            self._scouted_unknowns.append(u)
                            existing_keys.add(uk)
                    log.info(f"🕵️ Scout Mode: Tracked {len(unknowns_to_batch)} new unknown questions. Proceeding to next step with dummy answers.")
            except Exception as e:
                if str(e).startswith("DEFER_JOB:"):
                    raise e # Re-raise to break out of modal loop
                log.debug(f"Pre-scan batching error: {e}")
            # -------------------------------------------------

            # Handle selects and comboboxes FIRST (before text inputs)
            dropdown_roots = await self.page.locator(
                f"{self.active_modal_sel} select, "
                f"{self.active_modal_sel} [role='combobox']"
            ).all()

            for root in dropdown_roots:
                try:
                    # Skip disabled
                    if await root.is_hidden() or (await root.get_attribute("aria-disabled")) == "true":
                        continue
                    
                    question = await self._get_question_text(root)
                    is_edu_field = any(w in question.lower() for w in ["school", "university", "college", "institution", "education", "degree", "discipline", "major", "field of study", "academic"])

                    # Check if already has a REAL selection (not default)
                    if await root.evaluate("el => el.tagName === 'SELECT'"):
                        current_value = await root.input_value()
                        if current_value and current_value.strip() and current_value.strip() not in ["", "Select an option", "Please make a selection", "Choose"]:
                            if is_edu_field:
                                # For school: if it's not the user's authentic school, treat it as bogus and trigger deletion
                                if any(w in question.lower() for w in ["school", "university", "college", "institution", "education", "academic"]) and not same_school(await root.evaluate("el => el.options[el.selectedIndex]?.text || el.value"), MY_EDUCATION):
                                    log.warning(f"⚠️ School dropdown has bogus college '{current_value}'. Triggering education deletion!")
                                    self._education_has_unmatched_field = True
                                else:
                                    log.info(f"Education dropdown already has value: '{current_value}', skipping")
                                    continue
                            else:
                                log.info(f"Dropdown already has REAL value: '{current_value}', skipping")
                                continue
                    else:
                        current_text = (await root.text_content() or "").strip().lower()
                        if current_text not in ("", "select an option", "select", "choose", "please make a selection"):
                            if is_edu_field:
                                if any(w in question.lower() for w in ["school", "university", "college", "institution", "education", "academic"]) and not same_school(current_text, MY_EDUCATION):
                                    log.warning(f"⚠️ Combobox has bogus college '{current_text}'. Triggering education deletion!")
                                    self._education_has_unmatched_field = True
                                else:
                                    log.info(f"Education combobox already has value: '{current_text}', skipping")
                                    continue
                            else:
                                log.info(f"Combobox already has REAL selection: '{current_text}', skipping")
                                continue

                    self.collected_questions.append({"type": "dropdown", "text": question})
                    smart_answer = self._get_cached_or_smart_answer(question, "select")

                    log.info(f"🔽 Processing dropdown: '{question}...' - Answer: '{smart_answer}'")

                    is_country_dropdown = any(keyword in question.lower() for keyword in [
                        "country", "which country", "confirm the country",
                        "country you currently live", "country in which",
                        "currently reside", "where do you currently live", "where do you reside"
                    ])

                    is_native_select = await root.evaluate("el => el.tagName === 'SELECT'")
                    if is_country_dropdown and is_native_select:
                        log.info(f"🌍 DETECTED COUNTRY DROPDOWN: {question}")
                        options = await root.locator("option").all()
                        target_country = (MY_CURRENT_COUNTRY or "India").strip().lower()
                        country_found = False
                        not_listed_index = -1

                        for i, opt in enumerate(options):
                            txt = (await opt.text_content() or "").lower().strip()
                            val = (await opt.get_attribute("value") or "").lower().strip()
                            if target_country in txt or target_country in val:
                                await root.select_option(index=i)
                                log.info(f"✅ FOUND AND SELECTED {target_country.upper()}: {txt}")
                                country_found = True
                                break

                        if not country_found:
                            for i, opt in enumerate(options):
                                txt = (await opt.text_content() or "").lower().strip()
                                if any(phrase in txt for phrase in ["not listed", "not in list", "other", "others", "not mentioned", "not available", "unlisted"]):
                                    not_listed_index = i
                                    break
                            if not_listed_index >= 0:
                                await root.select_option(index=not_listed_index)
                                await asyncio.sleep(1.0)
                                self._country_not_in_list = True
                                log.info("🚨 FLAG SET: _country_not_in_list = True")
                        continue

                    smart_lower = (smart_answer or "").lower().strip()

                    if not is_native_select:
                        # Custom ARIA comboboxes expose [role='option'] in a popup listbox rather than native <option> tags.
                        await self._select_aria_combobox_option(root, smart_lower, is_edu_field)
                        continue

                    options_data = await root.evaluate("""
                        el => Array.from(el.options || []).map((o, idx) => ({
                            index: idx,
                            text: (o.text || '').trim().toLowerCase(),
                            value: (o.value || '').trim().toLowerCase()
                        }))
                    """)

                    match_found = False
                    if smart_lower:
                        for opt in options_data:
                            txt = opt["text"]
                            val = opt["value"]
                            if smart_lower == txt or smart_lower == val:
                                await root.select_option(index=opt["index"])
                                log.info(f"✅ Selected matching option '{txt}'")
                                match_found = True
                                break
                            elif smart_lower in txt or (len(txt) > 3 and txt in smart_lower):
                                await root.select_option(index=opt["index"])
                                log.info(f"✅ Selected partial matching option '{txt}'")
                                match_found = True
                                break

                    # Education-specific intelligent fallback
                    if not match_found and is_edu_field:
                        q_lower = question.lower()
                        if any(w in q_lower for w in ["degree", "highest level"]):
                            for opt in options_data:
                                txt = opt["text"]
                                if any(d in txt for d in ["bachelor", "b.tech", "undergraduate", "associate", "graduate", "other", "not listed"]):
                                    await root.select_option(index=opt["index"])
                                    log.info(f"🎓 Selected fallback degree option '{txt}'")
                                    match_found = True
                                    break
                        elif any(w in q_lower for w in ["discipline", "major", "field"]):
                            for opt in options_data:
                                txt = opt["text"]
                                if any(disc in txt for disc in ["computer", "information", "engineering", "science", "software", "other", "not listed"]):
                                    await root.select_option(index=opt["index"])
                                    log.info(f"🎓 Selected fallback discipline option '{txt}'")
                                    match_found = True
                                    break
                        elif any(w in q_lower for w in ["school", "university", "college", "institution", "education", "academic"]):
                            # Only the candidate's own school, else "Other". Never a similar-looking one.
                            opt = next((o for o in options_data if same_school(o["text"], MY_EDUCATION, strict=True)), None) \
                                or next((o for o in options_data if re.search(r"\bother\b|not listed|unlisted", o["text"])), None)
                            if opt:
                                await root.select_option(index=opt["index"])
                                log.info(f"🎓 Selected school option '{opt['text']}'")
                                match_found = True

                    # If this is an education field and still no authentic match was found, flag it!
                    if is_edu_field and not match_found:
                        self._education_has_unmatched_field = True
                        log.info(f"⚠️ Education field '{question}' has NO legitimate match. Will delete education block.")

                    # Generic fallback: ONLY for NON-EDUCATION dropdowns! Avoid picking fake universities or degrees!
                    if not match_found and len(options_data) > 1 and not is_edu_field:
                        chosen_idx = 1
                        for opt in options_data[1:]:
                            txt = opt["text"]
                            if txt and "select" not in txt and txt != "--":
                                chosen_idx = opt["index"]
                                break
                        await root.select_option(index=chosen_idx)
                        log.info(f"⚠️ No matching option found; selected non-empty fallback option index {chosen_idx}")

                except Exception as e:
                    log.debug(f"Dropdown error: {e}")

            # If an education dropdown could not be matched legitimately, delete the block immediately
            if getattr(self, "_education_has_unmatched_field", False):
                await self._handle_stuck_education_cards()

            # Handle follow-up country field
            if self._country_not_in_list:
                log.info("🔍 LOOKING FOR FOLLOW-UP COUNTRY TEXT FIELD...")
                await asyncio.sleep(0.5)
                
                all_text_inputs = await self.page.locator(
                    f"{self.active_modal_sel} input[type='text'], "
                    f"{self.active_modal_sel} textarea"
                ).all()
                
                for fu in all_text_inputs:
                    try:
                        current_value = (await fu.input_value() or "").strip()
                        if not current_value and self._country_not_in_list:
                            await fu.fill(MY_CURRENT_COUNTRY)
                            log.info(f"✅ FILLED FOLLOW-UP COUNTRY FIELD: {MY_CURRENT_COUNTRY}")
                            self._country_not_in_list = False
                            break
                    except Exception as e:
                        log.debug(f"Follow-up field error: {e}")

            # Fill text inputs
            text_inputs = await self.page.locator(
                f"{self.active_modal_sel} input[type='text'], "
                f"{self.active_modal_sel} input[type='number'], "
                f"{self.active_modal_sel} input[type='email'], "
                f"{self.active_modal_sel} input[type='tel'], "
                f"{self.active_modal_sel} input[type='date'], "
                f"{self.active_modal_sel} input:not([type]), "
                f"{self.active_modal_sel} textarea"
            ).all()

            for inp in text_inputs:
                try:
                    if await inp.is_disabled():
                        continue

                    current_value = (await inp.input_value()).strip()
                    question = await self._get_question_text(inp)
                    typ = (await inp.get_attribute("type") or "").lower()
                    name = (await inp.get_attribute("name") or "").lower()
                    placeholder = (await inp.get_attribute("placeholder") or "").lower()

                    # Joining date: written the way the field wants it, and another way if it was refused
                    if typ != "number" and asks_joining_date(question):
                        tries = self._date_tries.get(question, 0)
                        if tries and not stuck_clicks:
                            continue
                        day = joining_date(self.app_prefs.get("availability"), MY_NOTICE_PERIOD)
                        texts = date_texts(day, typ, f"{placeholder} {question}")
                        self._date_tries[question] = tries + 1
                        await inp.fill(texts[tries % len(texts)])
                        await inp.press("Tab")  # closes a calendar; Escape could close the whole form
                        log.info(f"📅 Joining date for '{question}': {texts[tries % len(texts)]}")
                        continue
                    if typ == "date":
                        log.warning(f"⚠️ No answer for the date question '{question}'")
                        continue

                    # Phone number handling - PRIORITY CHECK
                    if (typ == "tel" or 
                        any(phone_word in (name + placeholder + question.lower()) for phone_word in ["phone", "mobile", "contact"]) or
                        "phone number" in question.lower() or
                        "mobile phone" in question.lower()):
                        
                        if not self._phone_filled:
                            if not current_value or current_value.lower() == "yes" or not current_value.replace("+", "").replace("-", "").replace(" ", "").isdigit():
                                answer = user["phone"]
                                await inp.click()
                                await inp.fill("")
                                await asyncio.sleep(0.1)
                                await inp.fill(answer)
                                log.info(f"📱 Filled phone: {answer}")
                                self._phone_filled = True
                        continue

                    # Location handling
                    elif (any(word in question.lower() for word in ["location", "city", "where do you", "live", "reside"]) and 
                        not any(word in question.lower() for word in ["country"])):
                        
                        if current_value and current_value.lower() not in ["yes", "no"] and len(current_value.strip()) > 2:
                            log.info(f"Location field already has REAL value: '{current_value}', skipping")
                            self._location_filled = True
                            continue
                        
                        if not self._location_filled:
                            success = await self._handle_location_autocomplete(inp, MY_CURRENT_CITY)
                            if success:
                                self._location_filled = True
                                continue
                            else:
                                log.warning(f"⚠️ Location autocomplete failed for {question}. Falling back to standard text fill.")
                        else:
                            log.info(f"⚠️ Another location field '{question}' found. Using standard text fill.")

                    # Check for validation errors early
                    error_found = False
                    if current_value:
                        try:
                            error_found = await inp.evaluate("""el => {
                                const container = el.closest('.jobs-easy-apply-form-element') || 
                                                  el.closest('.fb-dash-form-element') || 
                                                  el.closest('.artdeco-text-input--container') || 
                                                  el.parentElement.parentElement;
                                if (!container) return false;
                                return container.querySelectorAll('.artdeco-inline-feedback--error, [role="alert"], p[id*="error"]').length > 0;
                            }""")
                        except Exception:
                            pass
                            
                        # If it has a value AND no error, it's valid, so skip it!
                        if not error_found:
                            continue

                    # Other field handling
                    if typ == "email" or "email" in name:
                        await inp.fill(user["email"])
                    elif "first" in name:
                        await inp.fill(user["first"])
                    elif "middle" in name.lower() or "middle" in question.lower():
                        await inp.fill("")
                        continue
                    elif "last" in name:
                        await inp.fill(user["last"])
                    elif self._country_not_in_list and any(w in (placeholder + question.lower()) for w in ["country", "specify", "other"]):
                        continue
                    else:
                        input_mode_attr = (await inp.get_attribute("inputmode") or "").lower()
                        txt_f_type = "number" if (typ == "number" or input_mode_attr in ("numeric", "decimal")) else "text"
                        answer = self._get_cached_or_smart_answer(question, txt_f_type)
                        
                        # Scout mode dummy answers
                        if self._is_scouted_unknown(question):
                            for dummy in ["0", "1", "Yes"]:
                                await inp.fill(dummy)
                                await inp.dispatch_event("input")
                                await inp.dispatch_event("change")
                                await asyncio.sleep(0.5)
                                try:
                                    error = await inp.evaluate("""el => {
                                        const c = el.closest('.jobs-easy-apply-form-element') || 
                                                  el.closest('.fb-dash-form-element') || 
                                                  el.parentElement?.parentElement;
                                        return c ? c.querySelectorAll('.artdeco-inline-feedback--error, [role="alert"], p[id*="error"]').length > 0 : false;
                                    }""")
                                except Exception:
                                    error = False
                                if not error:
                                    break
                            continue
                            
                        original_answer = str(answer).strip() if answer is not None else ""
                        
                        # Handle null/None/empty
                        if not original_answer or original_answer.lower() == "null" or original_answer.lower() == "none":
                            val = "0"
                        else:
                            # Try parsing as float first to handle decimals like 0.8
                            try:
                                numeric = float(original_answer)
                                if numeric >= 100000 and any(k in question.lower() for k in ["in lpa", "in lakh", "lpa"]):
                                    numeric = numeric / 100000.0
                                val = str(int(math.floor(numeric))) if numeric >= 0 else "0"
                            except ValueError:
                                # It's not a direct number. Let's see if the field is numeric or expects a number
                                input_type = (await inp.get_attribute("type") or "").lower()
                                input_mode = (await inp.get_attribute("inputmode") or "").lower()
                                inp_tag = (await inp.evaluate("el => (el.tagName || '').toLowerCase()") or "")
                                q_low = question.lower()
                                is_numeric_field = (
                                    input_type == "number" or
                                    input_mode in ["numeric", "decimal"] or
                                    (
                                        inp_tag != "textarea" and (
                                            any(word in q_low for word in [
                                                "ctc", "salary", "fixed component", "experience", "years",
                                                "notice period", "days", "months", "c fixed", "notice",
                                                "compensation", "joining within", "days to join", "how soon"
                                            ])
                                            or bool(re.search(r"\bexp\b", q_low))
                                        )
                                    )
                                )
                                
                                if is_numeric_field:
                                    ans_lower = original_answer.lower()
                                    if ans_lower in ["negotiable", "immediate"]:
                                        if any(x in question.lower() for x in ["expected ctc", "expected salary", "expected fixed", "desired salary", "ectc"]):
                                            comp_ans = self._get_compensation_answer(question, "number")
                                            val = comp_ans if comp_ans is not None else str(MY_EXPECTED_CTC or "0")
                                        else:
                                            val = "0"
                                    else:
                                        # Extract the first digits from string (e.g. "30 days" -> 30)
                                        match = re.search(r'\d+', original_answer)
                                        val = match.group(0) if match else "0"
                                else:
                                    val = original_answer
                            
                        await inp.fill(val)
                        await inp.dispatch_event("input")
                        await inp.dispatch_event("change")
                        await asyncio.sleep(0.5)
                        
                        # In-place dynamic validation retry loop
                        for _retry in range(3):
                            try:
                                error_now = await inp.evaluate("""el => {
                                    const c = el.closest('.jobs-easy-apply-form-element') || 
                                              el.closest('.fb-dash-form-element') || 
                                              el.parentElement?.parentElement;
                                    return c ? c.querySelectorAll('.artdeco-inline-feedback--error, [role="alert"], p[id*="error"]').length > 0 : false;
                                }""")
                            except Exception:
                                error_now = False
                                
                            if not error_now:
                                break
                                
                            log.warning(f"⚠️ Retry {_retry+1}: invalid value '{val}' for '{question}'")
                            
                            if _retry == 0:
                                val = "0"
                            elif _retry == 1:
                                val = "1"
                            else:
                                val = original_answer
                                
                            await inp.fill(val)
                            await inp.dispatch_event("input")
                            await inp.dispatch_event("change")
                            await asyncio.sleep(0.5)

                except Exception as e:
                    log.error(f"Text input error for '{question}': {e}")


            # ── Handle Radio Buttons (Semantic & Container Text) ───────────
            try:
                radios = await self.page.locator(f"{self.active_modal_sel} input[type='radio']").all()
                seen_groups = set()

                for radio in radios:
                    try:
                        name = await radio.get_attribute("name") or ""
                        # If name attribute is missing, group by unique fieldset or parent id
                        if not name:
                            name = await radio.evaluate("el => el.closest('fieldset')?.getAttribute('aria-describedby') || el.closest('fieldset')?.id || ''")
                        if not name or name in seen_groups:
                            continue
                        seen_groups.add(name)

                        group = self.page.locator(f'input[type="radio"][name="{name}"]') if name else self.page.locator("input[type='radio']")
                        group_radios = await group.all()

                        # Extract question prompt from radios or enclosing fieldset
                        question = ""
                        for r in group_radios:
                            q_cand = await self._get_question_text(r)
                            if q_cand and q_cand != "Unknown question":
                                question = q_cand
                                break

                        if not question and len(group_radios) > 0:
                            question = await self._get_legend_or_fieldset_text(group_radios[0])

                        if question:
                            # Check if any radio in the group is already checked
                            any_checked = any([await r.is_checked() for r in group_radios])
                            if any_checked:
                                log.info(f"Radio group for '{question}' already has a selection, skipping")
                                continue

                            smart_answer = self._get_cached_or_smart_answer(question, "radio").lower()
                            log.info(f"🔘 Processing radio: '{question}' - Answer: '{smart_answer}'")
                            
                            async def _select_radio_option(target_r, target_lbl):
                                clicked = False
                                if await target_lbl.count() and await target_lbl.is_visible():
                                    try:
                                        await target_lbl.click(timeout=1500)
                                        clicked = await target_r.is_checked()
                                    except Exception:
                                        pass
                                if not clicked:
                                    try:
                                        # Click the option row container that holds the click listener
                                        await target_r.evaluate("""el => {
                                            let row = el.closest('div');
                                            while (row && row.textContent.trim().length === 0 && row.parentElement && row.parentElement.tagName !== 'FIELDSET') {
                                                row = row.parentElement;
                                            }
                                            if (row) row.click();
                                            else el.click();
                                        }""")
                                        await asyncio.sleep(0.2)
                                        clicked = await target_r.is_checked()
                                    except Exception:
                                        pass
                                if not clicked:
                                    try:
                                        await target_r.check(force=True)
                                    except Exception:
                                        await target_r.dispatch_event("click")
                                await target_r.dispatch_event("input")
                                await target_r.dispatch_event("change")
                                await asyncio.sleep(0.3)

                            match_found = False
                            for r in group_radios:
                                value_attr = (await r.get_attribute("value") or "").lower()
                                rid = await r.get_attribute("id") or ""
                                lbl = self.page.locator(f'label[for="{rid}"]').first
                                lbl_txt = (await lbl.text_content() or "").strip().lower() if await lbl.count() else ""

                                # If label text is empty, extract text from the option row container
                                if not lbl_txt:
                                    row_text = await r.evaluate("""el => {
                                        let row = el.closest('div');
                                        while (row && row.textContent.trim().length === 0 && row.parentElement && row.parentElement.tagName !== 'FIELDSET') {
                                            row = row.parentElement;
                                        }
                                        return row ? row.textContent.trim() : '';
                                    }""")
                                    lbl_txt = (row_text or "").strip().lower()

                                is_match = self._radio_option_matches(smart_answer, lbl_txt, value_attr)

                                if is_match:
                                    await _select_radio_option(r, lbl)
                                    log.info(f"✅ Selected radio button matching '{smart_answer}' (Option: '{lbl_txt}')")
                                    match_found = True
                                    break
                            
                            if not match_found:
                                log.warning(f"⚠️ Could not find exact match for '{smart_answer}', falling back...")
                                fallback_success = False
                                for r in group_radios:
                                    value_attr = (await r.get_attribute("value") or "").lower()
                                    rid = await r.get_attribute("id") or ""
                                    lbl = self.page.locator(f'label[for="{rid}"]').first
                                    lbl_txt = (await lbl.text_content() or "").strip().lower() if await lbl.count() else ""
                                    if not lbl_txt:
                                        row_text = await r.evaluate("""el => {
                                            let row = el.closest('div');
                                            while (row && row.textContent.trim().length === 0 && row.parentElement && row.parentElement.tagName !== 'FIELDSET') {
                                                row = row.parentElement;
                                            }
                                            return row ? row.textContent.trim() : '';
                                        }""")
                                        lbl_txt = (row_text or "").strip().lower()

                                    if self._is_positive_radio_option(lbl_txt, value_attr):
                                        await _select_radio_option(r, lbl)
                                        log.warning(f"✅ Fallback radio to Yes/True (Option: '{lbl_txt}')")
                                        fallback_success = True
                                        break
                                        
                                if not fallback_success and len(group_radios) > 0:
                                    log.warning("⚠️ No Yes/True found, selecting the first option as a last resort")
                                    r = group_radios[0]
                                    rid = await r.get_attribute("id") or ""
                                    lbl = self.page.locator(f'label[for="{rid}"]').first
                                    await _select_radio_option(r, lbl)

                    except Exception as e:
                        log.debug(f"Radio error: {e}")
            except Exception as e:
                log.debug(f"Radio scan error: {e}")

            # ── Handle ARIA Radiogroups (role='radiogroup') ───────────────
            try:
                radio_groups = await self.page.locator(f"{self.active_modal_sel} [role='radiogroup']").all()
                for group in radio_groups:
                    try:
                        # Support both native inputs and ARIA custom radios inside radiogroup
                        aria_radios = await group.locator("input[type='radio'], [role='radio']").all()
                        if not aria_radios:
                            continue
                        
                        any_checked = False
                        for r in aria_radios:
                            is_ch = await r.is_checked() if (await r.get_attribute("type")) == "radio" else (await r.get_attribute("aria-checked")) == "true"
                            if is_ch:
                                any_checked = True
                                break
                        if any_checked:
                            continue

                        question = await self._get_question_text(aria_radios[0])
                        if not question or question == "Unknown question":
                            question = await self._get_legend_or_fieldset_text(aria_radios[0])
                        smart_answer = self._get_cached_or_smart_answer(question, "radio").lower() if question else "yes"

                        match_found = False
                        for r in aria_radios:
                            txt = await r.evaluate("""el => {
                                let row = el.closest('div');
                                while (row && row.textContent.trim().length === 0 && row.parentElement && row.parentElement.tagName !== 'FIELDSET') {
                                    row = row.parentElement;
                                }
                                return row ? row.textContent.trim() : (el.parentElement ? el.parentElement.textContent.trim() : el.textContent.trim());
                            }""")
                            txt = (txt or "").strip().lower()
                            value_attr = (await r.get_attribute("value") or "").lower()
                            
                            is_match = self._radio_option_matches(smart_answer, txt, value_attr)

                            if is_match:
                                try:
                                    await r.click(timeout=1500)
                                except Exception:
                                    await r.evaluate('el => el.click()')
                                log.info(f"✅ Selected ARIA radiogroup option matching '{smart_answer}' ('{txt}')")
                                await asyncio.sleep(0.3)
                                match_found = True
                                break
                        
                        if not match_found and len(aria_radios) > 0:
                            r = aria_radios[0]
                            try:
                                await r.click(timeout=1500)
                            except Exception:
                                await r.evaluate('el => el.click()')
                            await asyncio.sleep(0.3)
                    except Exception as e:
                        log.debug(f"ARIA radio group error: {e}")
            except Exception as e:
                log.debug(f"ARIA radio finding error: {e}")

            # ── Handle Checkboxes (Agreements, Consents & Declarations) ──────
            try:
                checkboxes = await self.page.locator(f"{self.active_modal_sel} input[type='checkbox']").all()
                for cb in checkboxes:
                    try:
                        if await cb.is_checked():
                            continue

                        cb_id = await cb.get_attribute("id") or ""
                        cb_lbl = self.page.locator(f'label[for="{cb_id}"]').first if cb_id else None
                        cb_text = (await cb_lbl.text_content() or "").strip() if cb_lbl and await cb_lbl.count() else ""
                        
                        if not cb_text:
                            cb_text = await cb.evaluate("""el => {
                                let row = el.closest('div');
                                while (row && row.textContent.trim().length === 0 && row.parentElement) {
                                    row = row.parentElement;
                                }
                                return row ? row.textContent.trim() : '';
                            }""")
                        if not cb_text:
                            cb_text = await cb.get_attribute("aria-label") or ""

                        cb_lower = (cb_text or "").lower()

                        # Skip optional "follow company" checkboxes
                        if "follow" in cb_lower and "company" in cb_lower:
                            continue

                        # Check if required or a standard legal/terms consent declaration
                        is_required = (
                            (await cb.get_attribute("required")) is not None or
                            (await cb.get_attribute("aria-required")) == "true" or
                            "*" in cb_lower or
                            any(w in cb_lower for w in ["agree", "consent", "certify", "acknowledge", "terms", "policy", "authorized", "understand", "confirm"])
                        )

                        if is_required:
                            checked = False
                            if cb_lbl and await cb_lbl.count() and await cb_lbl.is_visible():
                                try:
                                    await cb_lbl.click(timeout=1500)
                                    checked = await cb.is_checked()
                                except Exception:
                                    pass
                            if not checked:
                                try:
                                    await cb.check(force=True)
                                except Exception:
                                    await cb.evaluate('el => el.click()')
                            await cb.dispatch_event("input")
                            await cb.dispatch_event("change")
                            log.info(f"✅ Checked mandatory checkbox: '{cb_text[:60]}'")
                            await asyncio.sleep(0.2)
                    except Exception as e:
                        log.debug(f"Checkbox item error: {e}")
            except Exception as e:
                log.debug(f"Checkbox scan error: {e}")

            # Check for save dialog before clicking buttons
            await self._handle_save_dialog()

            # If education fields are incomplete/unmatched, delete block to clear validation blockers
            await self._handle_stuck_education_cards()

            # Scroll modal bottom
            await self._scroll_modal_bottom()
            await asyncio.sleep(1)

            # Safe button click
            await self._mark_form()
            step_before = await self._read_form(STEP_SIGNATURE_JS, "")
            label, clicked = await safe_click_modal_button()
            
            if not clicked:
                if self._scouted_unknowns:
                    pass # removed local import
                    log.info(f"🕵️ Scout Mode: Next button not clickable or not found, but we have {len(self._scouted_unknowns)} scouted unknowns. Deferring job.")
                    raise Exception(f"DEFER_JOB:{json.dumps(self._scouted_unknowns)}")
                log.warning("No Next/Submit button found")
                return False

            # Check for save dialog after clicking
            await self._handle_save_dialog()

            # Only mark as success if "Submit application" was clicked (final submission)
            if "submit application" in label:
                if await self._confirm_submitted():
                    log.info("🎉 Application submitted successfully!")
                    if not self._resume_uploaded:
                        log.warning("⚠️ This application went out with LinkedIn's saved resume: the form gave no place to upload the tailored one")
                    return True
                problems = await self._read_form(FORM_PROBLEMS_JS, [])
                if not problems:
                    self.failure_reason = "LinkedIn did not confirm the application"
                    log.error("❌ Submit was clicked but LinkedIn did not confirm it, and shows no error")
                    return False
            
            # If just "Submit" or other buttons, continue to next step
            if any(k in label for k in ("finish", "done")):
                log.info("🎉 Application completed!")
                return True

            # Did the form move on? If not, say why instead of clicking until the step limit.
            if not step_before or await self._step_changed(step_before):
                stuck_clicks = 0
                continue
            stuck_clicks += 1
            problems = await self._read_form(FORM_PROBLEMS_JS, [])
            log.warning(f"🧱 '{label}' did not move the form on ({stuck_clicks}/{MAX_STUCK_CLICKS}). Form says: {problems or 'nothing'}")
            if stuck_clicks >= MAX_STUCK_CLICKS:
                if self._scouted_unknowns:
                    raise Exception(f"DEFER_JOB:{json.dumps(self._scouted_unknowns)}")
                self.failure_reason = f"form not accepted: {problems[0][:90]}" if problems else "form did not move on"
                return False

        log.error("❌ Wizard limit reached without submission")
        if self._scouted_unknowns:
            pass # removed local import
            log.info(f"🕵️ Scout Mode: Wizard limit reached, but we have {len(self._scouted_unknowns)} scouted unknowns. Deferring job.")
            raise Exception(f"DEFER_JOB:{json.dumps(self._scouted_unknowns)}")
        return False

    def reset_for_new_job(self):
        """Reset agent state for new job application"""
        self.collected_questions.clear()
        self._resume_uploaded = False
        self._country_not_in_list = False
        self._country_picked = False
        self._phone_filled = False
        self._location_filled = False
        self._scouted_unknowns.clear()
        self._chooser_registered = False
        self._field_attempts.clear()
        self._date_tries.clear()
        self._education_has_unmatched_field = False
        self._education_delete_tries = 0
        self._resume_confirmed = False
        self.failure_reason = ""
        self.active_modal_sel = ".artdeco-modal"
        log.info("🔄 Agent state reset for new job")


# ╰──────────────────────────────────────────────────────────╯

# ──────────────────────── HELPERS ─────────────────────────
def make_resume_payload(b64: str) -> FilePayload:
    return FilePayload(
        name= RESUME_FILENAME,
        mimeType= RESUME_MIMETYPE,
        buffer=base64.b64decode(b64),
    )


def normalize_company_name(company_name: str | None) -> str:
    if not company_name:
        return "Unknown company"
    return " ".join(str(company_name).split())

SESSION_LOST = "Session connection lost"
RECONNECT_MESSAGE = "Your LinkedIn connection has expired. Reconnect LinkedIn on your Profile page, then start again."


def is_session_lost(error) -> bool:
    return SESSION_LOST.lower() in str(error).lower()


async def has_session_cookie(context) -> bool:
    """LinkedIn keeps the sign-in in the li_at cookie: without it every page is the signed-out one."""
    try:
        return any(c["name"] == "li_at" for c in await context.cookies(["https://www.linkedin.com"]))
    except Exception as e:
        log.warning(f"Could not read cookies: {e}")
        return True  # unknown: let the page checks decide


async def login(page: Page, user_id: str|None, password: str| None) -> bool:
    try:
        log.info("🌐 Checking session login status...")
        await page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=20000)
        await asyncio.sleep(10)
    except Exception as e:
        log.warning(f"Initial feed check failed: {e}")

    # ── Check for Saved Account Chooser screen (/uas or login with masked email) ──
    for attempt in range(3):
        if "login" in page.url or "/uas" in page.url:
            try:
                import re
                masked_elem = page.get_by_text(re.compile(r"\*+@"))
                if await masked_elem.count() > 0:
                    log.info(f"👤 Saved account chooser detected (attempt {attempt + 1}/3). Clicking profile card...")
                    await masked_elem.first.click()
                    try:
                        await page.wait_for_navigation(timeout=8000)
                    except Exception:
                        await asyncio.sleep(2)
                    
                    if "login" not in page.url and "/uas" not in page.url:
                        log.info("✅ Session successfully resumed from Account Chooser!")
                        break
            except Exception as chooser_e:
                log.warning(f"Account chooser check failed in apply_agent: {chooser_e}")
        else:
            break

    if "login" in page.url or "/uas" in page.url:
        log.error("❌ Stuck on login page after account chooser attempts.")
        raise Exception("Stuck on login page - navigation failed")

    if "login" not in page.url:
        if not await has_session_cookie(page.context):
            log.error("❌ The saved LinkedIn session is signed out (no li_at cookie)")
            raise Exception(f"{SESSION_LOST} (signed out).")
        log.info("✅ Already logged in")
        return True

    log.info("🔐 Logging in using provided payload credentials...")
    if not user_id or not password:
        log.error("❌ MISSING CREDENTIALS: No saved session found and no credentials provided in payload.")
        return False
        
    if "login" not in page.url:
        await page.goto(LINKEDIN_LOGIN_URL, wait_until="domcontentloaded", timeout=20000)
        await asyncio.sleep(2)
        
    await page.fill('input[type="email"]:visible', user_id)
    await page.fill('input[type="password"]:visible', password)
    await page.click('button:has-text("Sign in"):not(:has-text("Apple")):not(:has-text("Microsoft")):visible, button:has-text("Log in"):not(:has-text("Apple")):not(:has-text("Microsoft")):visible, button[type="submit"]:visible')

    for _ in range(30):
        await asyncio.sleep(1)
        if "/feed" in page.url:
            log.info("✅ Login successful")
            return True
        if any(x in page.url for x in ("/captcha", "/challenge", "/checkpoint")):
            log.error("❌ Login challenge encountered")
            await asyncio.sleep(200)
            return False

    log.error("❌ Login timeout")
    return False

async def safe_goto(page: Page, url: str, retries: int = 3) -> bool:
    # ── Diagnostic: verify cookies are alive before navigation ──
    try:
        ctx = page.context
        cookies = await ctx.cookies(["https://www.linkedin.com"])
        li_at = [c for c in cookies if c["name"] == "li_at"]
        jsession = [c for c in cookies if c["name"] == "JSESSIONID"]
        log.info(f"🍪 PRE-NAV cookie check: li_at={'YES' if li_at else '⚠️ MISSING'}, JSESSIONID={'YES' if jsession else '⚠️ MISSING'}, total={len(cookies)}")
        if not li_at:
            log.error("❌ li_at cookie is MISSING before navigation - session was lost!")
            raise Exception(f"{SESSION_LOST} (cookie missing).")
    except Exception as diag_e:
        if is_session_lost(diag_e):
            raise
        log.warning(f"Cookie diagnostic failed: {diag_e}")

    for attempt in range(retries):
        try:
            log.info(f"🌐 Navigating to job page (attempt {attempt + 1})")
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(2)
            
            # ── Diagnostic: check if we landed on a logged-out page ──
            current_url = page.url
            if "/login" in current_url or "signup" in current_url:
                log.error(f"❌ POST-NAV: redirected to login page! URL={current_url}")
                raise Exception(f"{SESSION_LOST} (redirected to login).")
            
            return True
        except Exception as e:
            if is_session_lost(e):
                raise
            log.warning(f"Navigation attempt {attempt + 1} failed: {e}")
            if attempt < retries - 1:
                await asyncio.sleep(3)

    log.error(f"❌ Failed to navigate to {url}")
    return False

def parse_pdf(url : str):
    extracted_text = extract_pdf_text_from_url(url)
    if not extracted_text.strip():
        print("Warning: no text extracted from PDF")
    else:
        print(f"Extracted text (preview):\n{extracted_text[:1000]}")
    return extracted_text

def gemini_prompt_builder(resume_text):
    return (
        "You are a professional resume parser. Extract the following information from the resume text below, returning valid JSON only:\n\n"
        "{\n"
        '  "candidate_name": "string with all spaces replaced by underscores",\n'
        '  "location": {\n'
        '    "city": "string or null",\n'
        '    "state": "string or null",\n'
        '    "country": "string or null",\n'
        '    "full_location": "string or null"\n'
        '  },\n'
        '  "user": {\n'
        '    "first": "string first name of the user from resume",\n'
        '    "last": "string last name of the user from the resume",\n'
        '    "email": "string email of the user from the resume",\n'
        '    "phone": "string phone number of the user from the resume"\n'
        '  },\n'
        '  "general_experience_years": "float number representing total professional experience years",\n'
        '  "known_tech_experience_years": "float number representing years of experience on explicitly known technologies in the provided list like personal projects experience",\n'
        '  "unknown_tech_experience_years": "float number representing years on any other tech or unclear mentions or else null",\n'
        '  "current_ctc": "string representing current salary or null if missing",\n'
        '  "expected_ctc": "string representing expected salary or null if missing",\n'
        '  "notice_period": "string representing notice period or null if not present",\n'
        '  "tech_stacks": ["string"],\n'
        '  "tools": ["string"],\n'
        '  "sure_skills": ["string"],\n'
        '  "additional_skills": ["string"]\n'
        "}\n\n"
        "Notes:\n"
        "- Use null for missing strings, [] for empty lists.\n"
        "- Do NOT invent any skills or tools not implied by or found in the resume text.\n"
        "- Focus only on real, clearly stated technical skills. Strictly follow the provided resume text only.\n"
        "- Additional skills must be limited to max 5, relevant to the domain/context suggested by the resume.\n"
        "- Output must be strict JSON only, no explanation or extra text.\n\n"
        "Resume text:\n\"\"\"\n"
        + resume_text +
        "\n\"\"\"\n"
    )


# ─────────────────────────── MAIN ──────────────────────────
async def main(
    jobs_queue: asyncio.Queue = None,
    user_id: str | None = None,
    password: str | None = None,
    resume_url: str | None = None,
    progress_user: str | None = None,
    log_callback = None,
    total_jobs: int = 0,
    jobs_applied_counter: list | None = None,
    user_profile: dict = None,
    pw = None,
    browser = None,
    context = None,
    page = None,
    max_applies: int | None = None,
):
    if jobs_applied_counter is None:
        jobs_applied_counter = [0]



    global RESUME_FILENAME, FIRST_NAME, LAST_NAME, EMAIL, PHONE, MY_GENERAL_EXPERIENCE, MY_KNOWN_TECH_EXPERIENCE, MY_UNKNOWN_TECH_EXPERIENCE, MY_EMPLOYMENT_EXPERIENCE, MY_HANDS_ON_EXPERIENCE, MY_CURRENT_CTC, MY_EXPECTED_CTC, MY_NOTICE_PERIOD, MY_CURRENT_CITY, MY_CURRENT_STATE, MY_CURRENT_COUNTRY, MY_FULL_LOCATION, KNOWN_TECHNOLOGIES, MY_LINKEDIN_URL, MY_GITHUB_URL, MY_PORTFOLIO_URL, MY_EDUCATION
    
    try:    

        if not resume_url:
            raise Exception("resume_url is required")
            
        
        parsed = user_profile or {}
        
        if not parsed:
            raise Exception("No user profile found in DB. Please run job search first to parse resume.")


        if parsed.get("candidate_name"):
            RESUME_FILENAME = parsed["candidate_name"]
            if not RESUME_FILENAME.lower().endswith(".pdf"):
                RESUME_FILENAME += ".pdf"

        location = parsed.get("location", {})
        if location.get("city"):
            MY_CURRENT_CITY = location["city"]
        if location.get("state"):
            MY_CURRENT_STATE = location["state"]
        if location.get("country"):
            MY_CURRENT_COUNTRY = location["country"]
        if location.get("full_location"):
            MY_FULL_LOCATION = location["full_location"]

        user = parsed.get("user", {})
        if user.get("first"):
            FIRST_NAME = user["first"]
        if user.get("last"):
            LAST_NAME = user["last"]
        if user.get("email"):
            EMAIL = user["email"]
        if user.get("phone"):
            PHONE = user["phone"]

        if parsed.get("general_experience_years") is not None and parsed.get("general_experience_years") >= 0:
            MY_GENERAL_EXPERIENCE = parsed["general_experience_years"]
        else:
            MY_GENERAL_EXPERIENCE = 0.6  # default or fallback

        if parsed.get("known_tech_experience_years") is not None and parsed.get("known_tech_experience_years") >= 0:
            MY_KNOWN_TECH_EXPERIENCE = parsed["known_tech_experience_years"]
        else:
            MY_KNOWN_TECH_EXPERIENCE = 0.6  # default or fallback

        if parsed.get("unknown_tech_experience_years") is not None:
            MY_UNKNOWN_TECH_EXPERIENCE = parsed["unknown_tech_experience_years"]

        if parsed.get("current_ctc") is not None and float(parsed.get("current_ctc")) >= 0:
            MY_CURRENT_CTC = float(parsed["current_ctc"])

        if parsed.get("expected_ctc") is not None and float(parsed.get("expected_ctc")) >= 0:
            MY_EXPECTED_CTC = float(parsed["expected_ctc"])

        if parsed.get("notice_period") is not None:
            MY_NOTICE_PERIOD = str(notice_days(parsed))  # may be "30 days", not just a number

        # Override/Hydrate from structured application_preferences if present
        app_prefs = parsed.get("application_preferences") or {}
        if app_prefs:
            # 1. Experience: 2-way classification (Employment vs Hands-on)
            exp_prefs = app_prefs.get("experience") or {}
            if exp_prefs.get("hands_on_years") is not None:
                MY_HANDS_ON_EXPERIENCE = str(exp_prefs.get("hands_on_years"))
                MY_KNOWN_TECH_EXPERIENCE = str(exp_prefs.get("hands_on_years"))
                MY_GENERAL_EXPERIENCE = str(exp_prefs.get("hands_on_years"))
            if exp_prefs.get("employment_years") is not None:
                MY_EMPLOYMENT_EXPERIENCE = str(exp_prefs.get("employment_years"))

            # 2. Compensation
            comp_prefs = app_prefs.get("compensation") or {}
            expected_val = comp_prefs.get("expected_salary") or comp_prefs.get("expected_amount")
            if expected_val is not None and str(expected_val).strip() != "":
                MY_EXPECTED_CTC = str(expected_val)
            if comp_prefs.get("prefer_not_to_say_current") is True or comp_prefs.get("current_salary_mode") == "prefer_not_to_say":
                MY_CURRENT_CTC = "0"
            elif comp_prefs.get("current_salary") or comp_prefs.get("current_amount"):
                MY_CURRENT_CTC = str(comp_prefs.get("current_salary") or comp_prefs.get("current_amount"))

            # 3. Availability
            avail_prefs = app_prefs.get("availability") or {}
            if avail_prefs.get("notice_period"):
                MY_NOTICE_PERIOD = str(notice_days(avail_prefs))

            # 4. Work authorization
            auth_prefs = app_prefs.get("work_authorization") or {}
            if auth_prefs.get("citizenship"):
                MY_CURRENT_COUNTRY = auth_prefs.get("citizenship")

        # Dynamically build candidate skills from parsed profile (zero hardcoding)
        candidate_skills = (
            (parsed.get("tech_stacks") or []) + 
            (parsed.get("tools") or []) + 
            (parsed.get("sure_skills") or []) + 
            (parsed.get("additional_skills") or []) +
            (parsed.get("keywords") or [])
        )
        KNOWN_TECHNOLOGIES = list(set([str(t).lower().strip() for t in candidate_skills if str(t).strip() and len(str(t).strip()) >= 2]))

        links = parsed.get("links", {}) or {}
        if isinstance(links, dict):
            if links.get("linkedin_url"):
                MY_LINKEDIN_URL = links["linkedin_url"]
            if links.get("github_url"):
                MY_GITHUB_URL = links["github_url"]
            if links.get("portfolio_url"):
                MY_PORTFOLIO_URL = links["portfolio_url"]

        if parsed.get("education") and isinstance(parsed.get("education"), list):
            MY_EDUCATION = parsed["education"]
    
    except Exception as e:
        print(f"fetching details from resume failed in applier agent: {e}")
    
    # ── Load jobs ─────────────────────────────────────────────────────────────

    if total_jobs == 0:
        total_jobs = 1

    log.info(f"📋 Loaded {total_jobs} job(s) to process via Queue")

   # ── Browser setup ─────────────────────────────────────────────────────────

    if not browser:
        if log_callback:
            log_callback({"progress": 6, "status": "processing", "message": "Connecting to server..."})
        pw = await async_playwright().start()
        launch_kwargs = {
            "headless": HEADLESS,
            
            "args": [
                '--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', '--no-zygote', '--disable-extensions', '--disable-background-networking', '--disable-renderer-backgrounding', '--no-first-run', '--mute-audio', '--metrics-recording-only'
            ]
        }
        
        browser = await pw.chromium.launch(**launch_kwargs)
        
        db_context = None
        if not progress_user:
            raise Exception("Progress user not found")
        db_context = get_linkedin_context(progress_user)
        
        if db_context:
            print(f"FOUND STORAGE STATE IN DB!")
            print(f"Creating new context with current browser using saved state!")
            
            context = await browser.new_context(
                storage_state=db_context,
                **LINKEDIN_CONTEXT_OPTIONS
            )
        else:
            context = await browser.new_context(**LINKEDIN_CONTEXT_OPTIONS)
        page = await context.new_page()
        await Stealth().apply_stealth_async(page)

        if not await login(page, user_id, password):
            raise Exception("Session login failed or credentials missing.")

    try:
        if log_callback:
            log_callback({"progress": 8, "status": "processing", "message": "Server connected"})

        # ── Diagnostic: baseline cookie check after login ──
        try:
            baseline_cookies = await context.cookies(["https://www.linkedin.com"])
            li_at_baseline = [c for c in baseline_cookies if c["name"] == "li_at"]
            log.info(f"🍪 BASELINE after login: li_at={'YES' if li_at_baseline else '⚠️ MISSING'}, total={len(baseline_cookies)}, page_url={page.url}")
        except Exception as diag_e:
            log.warning(f"Baseline cookie diagnostic failed: {diag_e}")

        # A signed-out state must never replace the saved one
        if not await has_session_cookie(context):
            raise Exception(f"{SESSION_LOST} (signed out before applying).")
        try:
            state = await context.storage_state()
            save_linkedin_context(progress_user, dict(state))
        except Exception as e:
            log.warning(f"Could not persist session storage state: {e}")

        agent = EasyApplyAgent(page, user_id=progress_user, user_profile=user_profile)
        applied = []
        failed = []
        new_applies_count = 0
        deferred_jobs = []
        questions_buffer = []
        job_tracker = {} # url -> list of questions
        daily_limit_hit = False

        # ── Helper: emit progress after each job outcome ──────────────
        def emit(success: bool, current_url: str | None, company_name: str | None, reason: str ="", is_already_applied: bool = False):
            nonlocal new_applies_count, daily_limit_hit
            jobs_applied_counter[0] += 1
            if success and not is_already_applied:
                new_applies_count += 1
                if max_applies is not None and new_applies_count >= max_applies:
                    log.warning(f"🛑 Reached remaining daily quota ({max_applies}). Stopping further applies cleanly.")
                    daily_limit_hit = True
            progress = min(int((jobs_applied_counter[0] / total_jobs) * 89) + 11, 99)

            company = normalize_company_name(company_name)

            # Verbose console log for debugging
            if is_already_applied:
                print(f"[apply] ✅ Already Applied ({jobs_applied_counter[0]}/{total_jobs}) - {company}")
            elif success:
                print(f"[apply] 📎 Applied ({jobs_applied_counter[0]}/{total_jobs}) - {company}")
            else:
                reason_part = f": {reason}" if reason else ""
                print(f"[apply] ❌ Skipped ({jobs_applied_counter[0]}/{total_jobs}) - {company}{reason_part}")

            # User-friendly Redis stream message
            if log_callback:
                if is_already_applied:
                    msg = f"Already Applied {jobs_applied_counter[0]}/{total_jobs} - {company}"
                    status = "already applied"
                elif success:
                    msg = f"Applied {jobs_applied_counter[0]}/{total_jobs} - {company}"
                    status = "applied"
                else:
                    reason_part = f": {reason}" if reason else ""
                    msg = f"Skipped {jobs_applied_counter[0]}/{total_jobs} - {company}{reason_part}"
                    status = "skipped"
                
                log_callback({
                    "progress": progress,
                    "status":   status,
                    "message":  msg,
                    "job_url":  current_url,
                    "job_company": company,
                    "success":  success,
                })

        async def process_job(job, idx, is_retry=False):
            nonlocal daily_limit_hit
            if daily_limit_hit or (max_applies is not None and new_applies_count >= max_applies):
                daily_limit_hit = True
                return
            
            url, b64 = job.get("job_url"), job.get("resume_binary")
            company_name = job.get("company_name")
            if not url or not b64:
                log.warning(f"Job {idx}: missing data (url={bool(url)}, b64={bool(b64)}) - skipped")
                if url:
                    failed.append(url)
                emit(False, url, company_name, "incomplete job data: missing resume") 
                return

            log.info(f"\n{'='*60}")
            log.info(f"📍 Processing Job {idx} {'(RETRY)' if is_retry else ''}")
            log.info(f"🔗 URL: {url}")
            log.info(f"{'='*60}")
            
            if not await safe_goto(page, url):
                failed.append(url)
                emit(False, url, company_name, "page unavailable") 
                return
            
            payload = make_resume_payload(b64)
            agent.reset_for_new_job()

            try:
                if not await agent.find_and_click_easy_apply():
                    log.warning("No Easy Apply button found - skipping")
                    failed.append(url)
                    emit(False, url, company_name, "direct apply only")
                    return
            except Exception as e:
                if str(e) == DAILY_LIMIT_REACHED:
                    log.warning("🛑 Daily Easy Apply limit hit on LinkedIn. Stopping gracefully...")
                    daily_limit_hit = True
                    return
                elif str(e) == "NO_LONGER_ACCEPTING":
                    log.warning("Job is no longer accepting applications - skipping")
                    failed.append(url)
                    emit(False, url, company_name, "not accepting applications")
                    return
                elif str(e) == "ALREADY_APPLIED":
                    log.info("Job already applied - marking as success/applied")
                    applied.append(url)
                    emit(True, url, company_name, is_already_applied=True)
                    return
                raise e

            try:
                agent.current_job = job
                success = await agent.fill_and_submit_modal(
                    user={
                        "first": FIRST_NAME,
                        "last": LAST_NAME,
                        "email": EMAIL,
                        "phone": PHONE,
                    },
                    resume_payload=payload,
                )

                if success:
                    applied.append(url)
                    log.info(f"✅ Job {idx} applied successfully! Total: {applied}")
                else:
                    failed.append(url)
                    log.warning(f"❌ Job {idx} application failed")

                emit(success, url, company_name, agent.failure_reason)
            except Exception as e:
                if str(e).startswith("DEFER_JOB:"):
                    # We hit an unknown question
                    unknowns = json.loads(str(e).replace("DEFER_JOB:", ""))
                    log.info(f"⏳ Deferring Job {idx} due to {len(unknowns)} unknown questions.")
                    
                    # Track this job
                    deferred_jobs.append(job)
                    job_tracker[url] = unknowns
                    
                    # Add to buffer (deduplicate by (question, field_type))
                    buf_keys = {agent._unknown_key(x) for x in questions_buffer}
                    for uq in unknowns:
                        uk = agent._unknown_key(uq)
                        if uk not in buf_keys:
                            questions_buffer.append(uq)
                            buf_keys.add(uk)
                    return
                else:
                    # Check if we have scouted unknowns
                    if getattr(agent, '_scouted_unknowns', []):
                        pass # removed local import
                        unknowns = list(agent._scouted_unknowns)
                        log.info(f"⏳ Deferring Job {idx} due to {len(unknowns)} scouted unknowns after modal error: {e}")
                        
                        # Track this job
                        deferred_jobs.append(job)
                        job_tracker[url] = unknowns
                        
                        # Add to buffer (deduplicate by (question, field_type))
                        buf_keys = {agent._unknown_key(x) for x in questions_buffer}
                        for uq in unknowns:
                            uk = agent._unknown_key(uq)
                            if uk not in buf_keys:
                                questions_buffer.append(uq)
                                buf_keys.add(uk)
                        return
                    failed.append(url)
                    log.error(f"❌ Job {idx} modal error: {e}")
                    emit(False, url, company_name)
            
            # Sleep longer to prevent LinkedIn's Easy Apply GraphQL rate limits
            await asyncio.sleep(random.randint(3, 6))

        # ── Pass 1: Initial Processing ───────────────────────────────────────
        idx_counter = 0
        while True:
            if daily_limit_hit:
                break
            batch = await jobs_queue.get()
            if batch is None:
                break
            
            for job in batch:
                if daily_limit_hit:
                    break
                idx_counter += 1
                await process_job(job, idx_counter)

        # ── Pass 2+: Retry Deferred Jobs (up to 5 passes) ────────────────────
        MAX_DEFER_RETRY_PASSES = 5
        for defer_pass in range(MAX_DEFER_RETRY_PASSES):
            if daily_limit_hit:
                break
            if not deferred_jobs and not questions_buffer:
                break
                
            # Process any buffered questions synchronously in chunks of 15
            if questions_buffer:
                if log_callback:
                    log_callback({
                        "progress": 50,
                        "status": "processing",
                        "message": f"Asking Groq for {len(questions_buffer)} questions in batches..."
                    })
                
                batch_size = 15
                for i in range(0, len(questions_buffer), batch_size):
                    chunk = questions_buffer[i:i+batch_size]
                    await agent._ask_groq_batch(chunk)
                questions_buffer.clear()

            if deferred_jobs and log_callback:
                log_callback({
                    "progress": 60,
                    "status": "retrying",
                    "message": (
                        f"Retrying {len(deferred_jobs)} jobs with AI answers "
                        f"(pass {defer_pass + 1}/{MAX_DEFER_RETRY_PASSES})..."
                    ),
                })

            jobs_to_retry = list(deferred_jobs)
            for d_job in jobs_to_retry:
                agent.current_job = d_job
                d_url = d_job.get("job_url")
                if d_url in job_tracker:
                    q_list = job_tracker[d_url]
                    # Check both candidate profile rules (_get_smart_answer) and Groq cache (_find_in_cache)
                    cached_map = agent.user_profile.get("cached_answers", {})
                    is_ready = all(
                        agent._get_smart_answer(*agent._unknown_key(q)) is not None
                        or agent._find_in_cache(agent._unknown_key(q)[0], cached_map, field_type=agent._unknown_key(q)[1]) is not None
                        for q in q_list
                    )
                    
                    # On final pass, force retry so form submission is attempted using smart fallbacks
                    if is_ready or defer_pass == MAX_DEFER_RETRY_PASSES - 1:
                        idx_counter += 1
                        if d_job in deferred_jobs:
                            deferred_jobs.remove(d_job)
                        del job_tracker[d_url]
                        await process_job(d_job, idx_counter, is_retry=True)

        # Anything still deferred after max passes → failed / skipped
        for d_job in list(deferred_jobs):
            d_url = d_job.get("job_url")
            d_company = d_job.get("company_name")
            log.warning(
                f"❌ Deferred job exhausted {MAX_DEFER_RETRY_PASSES} retry passes - skipping: {d_url}"
            )
            failed.append(d_url)
            emit(False, d_url, d_company, "deferred questions unresolved after retries")
            deferred_jobs.remove(d_job)
            if d_url in job_tracker:
                del job_tracker[d_url]

        # ── Batch summary log ─────────────────────────────────────────────

        log.info(f"\n{'='*60}")
        log.info(f"🎯 FINAL RESULTS:")
        log.info(f"✅ Successfully applied: {len(applied)}")
        log.info(f"❌ Failed applications: {len(failed)}")
        total_processed = len(applied) + len(failed)
        success_rate = (len(applied) / total_processed * 100) if total_processed > 0 else 0.0
        log.info(f"📊 Success rate: {success_rate:.1f}%")
        log.info(f"{'='*60}")

        # ── Delayed DB Write ─────────────────────────────────────────────
        user_email = (
            progress_user
            or agent.user_profile.get("email")
            or (agent.user_profile.get("user") or {}).get("email", "")
        )
        if (user_email or user_id) and agent.user_profile:
            from config import supabase
            try:
                q_user = supabase.table("User").select("user_data").limit(1)
                if user_email:
                    q_user = q_user.eq("email", user_email)
                else:
                    q_user = q_user.eq("id", user_id)
                res_u = q_user.execute()
                existing_ud = (res_u.data[0].get("user_data") or {}) if (res_u.data and len(res_u.data) > 0) else {}

                # Deep merge so application_preferences and other fields are never lost
                merged_ud = dict(existing_ud)
                for k, v in agent.user_profile.items():
                    if k == "cached_answers" and isinstance(v, dict):
                        merged_cached = {**(merged_ud.get("cached_answers") or {}), **v}
                        merged_ud["cached_answers"] = EasyApplyAgent._sanitize_cached_answers(merged_cached)
                    else:
                        merged_ud[k] = v

                if "application_preferences" in existing_ud and "application_preferences" not in agent.user_profile:
                    merged_ud["application_preferences"] = existing_ud["application_preferences"]

                update_q = supabase.table("User").update({"user_data": merged_ud})
                if user_email:
                    update_q = update_q.eq("email", user_email)
                else:
                    update_q = update_q.eq("id", user_id)
                update_q.execute()
                log.info("💾 Saved updated user profile to Supabase with preserved application preferences")
            except Exception as db_e:
                log.error(f"Failed to update Supabase cache: {db_e}")

        return {
            "applied": applied,
            "failed": failed,
            "success_rate": round(
                len(applied) / (len(applied) + len(failed)) * 100, 2
            ) if (len(applied) + len(failed)) > 0 else 0,
        }

    finally:
        await safe_close(context)
        await safe_close(browser)
        await pw.stop()

if __name__ == "__main__":
    asyncio.run(main(resume_url="https://uunldfxygooitgmgtcis.supabase.co/storage/v1/object/sign/user-resume/1756181362034_Sai%20%20Balaji%20.Net%20AWS.pdf?token=eyJraWQiOiJzdG9yYWdlLXVybC1zaWduaW5nLWtleV9iZjI4OTBiZS0wYmYxLTRmNTUtOTI3Mi0xZGNiNTRmNzNhYzAiLCJhbGciOiJIUzI1NiJ9.eyJ1cmwiOiJ1c2VyLXJlc3VtZS8xNzU2MTgxMzYyMDM0X1NhaSAgQmFsYWppIC5OZXQgQVdTLnBkZiIsImlhdCI6MTc1NjE4MTM2MywiZXhwIjoxNzU2MjY3NzYzfQ.t1ovmlXr_dpQJSVJFe-6cFsiysReflatBIv3UjlBBUw"))

async def setup_and_login(progress_user, user_id, password, log_callback=None):
    if log_callback:
        log_callback({"progress": 6, "status": "processing", "message": "Connecting to server..."})
    pw = await async_playwright().start()
    launch_kwargs = {
        "headless": HEADLESS,
        "args": [
            '--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', '--no-zygote', '--disable-extensions', '--disable-background-networking', '--disable-renderer-backgrounding', '--no-first-run', '--mute-audio', '--metrics-recording-only'
        ]
    }
    browser = await pw.chromium.launch(**launch_kwargs)
    try:
        db_context = get_linkedin_context(progress_user)
        if db_context:
            print(f"FOUND STORAGE STATE IN DB!")
            print(f"Creating new context with current browser using saved state!")
            context = await browser.new_context(
                storage_state=db_context,
                **LINKEDIN_CONTEXT_OPTIONS
            )
        else:
            context = await browser.new_context(**LINKEDIN_CONTEXT_OPTIONS)
        
        page = await context.new_page()
        await Stealth().apply_stealth_async(page)
        
        if not await login(page, user_id, password):
            raise Exception("Session login failed or credentials missing.")
            
        return pw, browser, context, page
    except Exception as e:
        try:
            await safe_close(browser)
            await pw.stop()
        except:
            pass
        raise e

def run_apply_pipeline(job_id: str, job_data: dict, log_callback):
    """
    Entry point for the apply_jobs Worker.
    Orchestrates the resume parsing and Playwright auto-apply.
    """
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_async_apply_pipeline(job_id, job_data, log_callback))
        finally:
            loop.close()
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise e

async def _async_apply_pipeline(job_id: str, job_data: dict, log_callback):
    from config import supabase
    pass # removed local import

    user_id = job_data["user_id"]
    input_data = job_data.get("input_data", {})
    output_data = job_data.get("output_data") or {}

    email = input_data.get("user_id") # email is passed
    resume_url = input_data.get("resume_url")
    jobs_to_apply = input_data.get("jobs", [])

    # Extract credentials from payload
    l_email = input_data.get("linkedin_id")
    l_pass = input_data.get("linkedin_password")

    # Pre-check credentials early to fail fast and save Gemini calls
    db_context = get_linkedin_context(email)
    if not db_context and (not l_email or not l_pass):
        raise Exception("MISSING CREDENTIALS: No saved session found and no credentials provided in payload.")

    if not jobs_to_apply:
        raise Exception("No jobs provided to apply to")

    log_callback({"progress": 2, "status": "in_progress", "message": "Initializing auto-applier pipeline..."})

    total_jobs = len(jobs_to_apply)

    # Fetch pre-parsed user profile + prior apply history for resume-aware idempotency.
    user_res = supabase.table("User").select("resume_url, user_data, applied_jobs, daily_apply_count, daily_apply_date").eq("email", email).execute()
    user_row = user_res.data[0] if user_res.data else {}
    if not resume_url:
        resume_url = user_row.get("resume_url") or ""
    user_profile = user_row.get("user_data", {}) or {}
    history_applied = set(user_row.get("applied_jobs") or [])

    from datetime import datetime, timezone
    today_str = datetime.now(timezone.utc).date().isoformat()

    db_daily_count = user_row.get("daily_apply_count") or 0
    db_daily_date = user_row.get("daily_apply_date")

    # Reset in DB if it's a new day
    if db_daily_date != today_str:
        try:
            supabase.table("User").update({
                "daily_apply_count": 0,
                "daily_apply_date": today_str
            }).eq("email", email).execute()
            db_daily_count = 0
        except Exception as reset_e:
            log.error(f"Failed to reset daily count in Supabase: {reset_e}")

    # Fetch dynamic daily apply limit from SystemConfig table
    max_daily_limit = MAX_DAILY_APPLICATIONS
    try:
        cfg_res = supabase.table("SystemConfig").select("value").eq("key", "MAX_DAILY_APPLY_LIMIT").execute()
        if cfg_res.data and cfg_res.data[0].get("value"):
            max_daily_limit = int(cfg_res.data[0]["value"])
    except Exception as cfg_e:
        log.warning(f"Could not fetch dynamic MAX_DAILY_APPLY_LIMIT from DB: {cfg_e}")

    # Proactive daily limit check & buffer slicing (remaining quota + up to 10 skip buffer)
    daily_remaining_quota = max(0, max_daily_limit - db_daily_count)
    if daily_remaining_quota <= 0:
        raise Exception(f"Daily Easy Apply limit of {max_daily_limit} reached. Stopping pipeline proactively.")

    # Resume from any checkpoint already persisted on this session's row.
    applied_so_far = list(output_data.get("applied", []))
    failed_so_far = list(output_data.get("failed", []))

    # Within this job_id: skip jobs already applied OR failed (don't redo work).
    # Across sessions (new job_id): also skip jobs already successfully applied.
    processed = set(applied_so_far) | set(failed_so_far) | history_applied
    remaining = [j for j in jobs_to_apply if j.get("job_url") not in processed]
    max_candidates_budget = daily_remaining_quota + 10
    if len(remaining) > max_candidates_budget:
        log.info(f"Capping candidate queue from {len(remaining)} to {max_candidates_budget} (quota={daily_remaining_quota} + 10 skip buffer)")
        remaining = remaining[:max_candidates_budget]

    # Safety-net: guarantee applied + failed == total_jobs. Any selected job that never
    # produces an applied/skipped event — one filtered out as already-applied, or dropped
    # by a producer-level abort — is recorded as failed here so no job silently vanishes.
    def reconcile_unaccounted(reason: str = "not processed"):
        accounted = set(applied_so_far) | set(failed_so_far)
        for j in jobs_to_apply:
            ju = j.get("job_url")
            if not ju or ju in accounted:
                continue
            accounted.add(ju)
            company = normalize_company_name(j.get("company_name"))
            if ju in history_applied:
                # Applied in a prior run — count it as applied (truthful), not failed,
                # so the success metric isn't penalised for a job that did succeed.
                applied_so_far.append(ju)
                log_callback({
                    "progress": 99, "status": "applied", "success": True,
                    "message": f"Applied (already applied) - {company}",
                    "job_url": ju, "job_company": company,
                })
            else:
                # Genuinely never processed — failed.
                failed_so_far.append(ju)
                log_callback({
                    "progress": 99, "status": "skipped", "success": False,
                    "message": f"Skipped ({reason}) - {company}",
                    "job_url": ju, "job_company": company,
                })

    # Everything already processed — finalize without launching the browser.
    if not remaining:
        reconcile_unaccounted()
        result = {
            "applied": applied_so_far,
            "failed": failed_so_far,
            "total_jobs": total_jobs,
        }
        log_callback({"progress": 100, "status": "done", "message": "All selected jobs already processed."})
        supabase.table("workflow_sessions").update({
            "status": "completed",
            "output_data": result,
        }).eq("id", job_id).execute()
        return

    already_applied_count = total_jobs - len(remaining)
    if already_applied_count > 0:
        log_callback({"progress": 5, "status": "in_progress", "message": f"{already_applied_count} out of {total_jobs} jobs were already applied. Proceeding with remaining {len(remaining)} jobs..."})
    else:
        log_callback({"progress": 5, "status": "in_progress", "message": f"Applying to all {total_jobs} jobs..."})

    # ── Durable per-job checkpoint ────────────────────────────────────────
    # Wraps log_callback: forwards every event to Redis, and on each terminal
    # per-job outcome (applied/skipped) persists progress to the DB so a
    # re-triggered worker never re-applies an already-processed job.
    def checkpoint_callback(ev):
        log_callback(ev)
        if not isinstance(ev, dict):
            return
        url = ev.get("job_url")
        status = ev.get("status")
        if not url or status not in ("applied", "already applied", "skipped"):
            return
        if status in ("applied", "already applied"):
            applied_so_far.append(url)
        else:
            failed_so_far.append(url)
        try:
            supabase.table("workflow_sessions").update({
                "output_data": {
                    "applied": applied_so_far,
                    "failed": failed_so_far,
                    "total_jobs": total_jobs,
                }
            }).eq("id", job_id).execute()
            # Persist successful applies to User.applied_jobs immediately so a
            # brand-new job_id (minted after a failed row) also skips them.
            if status == "applied":
                merged = list(history_applied | set(applied_so_far))
                
                # Fetch latest daily count first to prevent overwrite
                curr_user = supabase.table("User").select("daily_apply_count").eq("email", email).single().execute()
                new_count = (curr_user.data.get("daily_apply_count") or 0) + 1
                
                supabase.table("User").update({
                    "applied_jobs": merged,
                    "daily_apply_count": new_count,
                    "daily_apply_date": datetime.now(timezone.utc).date().isoformat()
                }).eq("email", email).execute()
        except Exception as e:
            print(f"Checkpoint write failed: {e}")

    jobs_queue = asyncio.Queue(maxsize=2)
    tailor_cancel_event = threading.Event()

    # ── Producer function: Batched Tailoring (only the remaining jobs) ──
    async def tailor_producer():
        try:
            # Check if tailoring is disabled (fast test / applier debugging mode)
            if not ENABLE_RESUME_TAILORING:
                log.info("⏩ Resume tailoring is disabled. Loading master resume binary...")
                log_callback({"progress": 10, "status": "in_progress", "message": "Tailoring turned off. Applying with master resume..."})
                import requests
                try:
                    resp = await asyncio.to_thread(requests.get, resume_url)
                    default_base64_resume = base64.b64encode(resp.content).decode("utf-8") if resp.status_code == 200 else ""
                except Exception as fe:
                    print(f"[tailor] Failed to fetch default resume binary: {fe}")
                    default_base64_resume = ""

                tailored_batch = [
                    {"job_url": j.get("job_url"), "resume_binary": default_base64_resume, "company_name": j.get("company_name")}
                    for j in remaining
                ]
                await jobs_queue.put(tailored_batch)
                await jobs_queue.put(None)
                print(f"[tailor] Tailoring bypassed. Pushed all {len(remaining)} jobs with master resume.")
                return

            from agents.tailor import process_batch, extract_resume_text
            user_data_str = json.dumps(user_profile) if user_profile else None
            
            # Fetch original untailored resume binary as fallback during tailoring
            import requests
            try:
                resp = await asyncio.to_thread(requests.get, resume_url)
                default_base64_resume = base64.b64encode(resp.content).decode("utf-8") if resp.status_code == 200 else ""
            except Exception as fe:
                print(f"[tailor] Failed to fetch default resume binary: {fe}")
                default_base64_resume = ""
            # 20 jobs per batch = one Gemini call (RPM-cheap on free tier). process_batch
            # -> tailor_jobs sends up to 20 in one structured-output call.
            batch_size = 20
            remaining_count = len(remaining)
            for i in range(0, remaining_count, batch_size):
                batch_jobs = remaining[i:i+batch_size]
                # Only log to Redis on the first batch to reduce noise
                if i == 0:
                    log_callback({"progress": 10, "status": "tailoring", "message": "Tailoring resumes..."})
                print(f"[tailor] Processing batch {(i//batch_size)+1} of {((remaining_count-1)//batch_size)+1}...")
                # Isolate each batch: a single tailoring failure must NOT abandon the
                # remaining batches. On failure, enqueue the jobs with default resume_binary
                # so the consumer still processes them.
                try:
                    raw_tailored = await asyncio.to_thread(
                        process_batch,
                        resume_url,
                        batch_jobs,
                        user_data_str,
                        0,
                        None,
                        tailor_cancel_event,
                    )
                    batch_job_map = {j.get("job_url"): j for j in batch_jobs}
                    tailored_batch = []
                    for t_item in raw_tailored:
                        orig = batch_job_map.get(t_item.get("job_url"), {})
                        tailored_batch.append({**orig, **t_item})
                except Exception as be:
                    print(f"[tailor] Batch {(i//batch_size)+1} failed ({be}); enqueueing with default resume")
                    tailored_batch = [
                        {**j, "resume_binary": default_base64_resume, "company_name": j.get("company_name"), "job_url": j.get("job_url")}
                        for j in batch_jobs
                    ]
                await jobs_queue.put(tailored_batch)
            # Send poison pill to signal queue exhaustion
            await jobs_queue.put(None)
        except Exception as e:
            print(f"Producer thread died: {e}")
            await jobs_queue.put(None)

    pw_instance = None
    browser_instance = None

    try:
        # Phase 1: Setup browser and verify login to fail fast (only needed when compiling with Gemini)
        if ENABLE_RESUME_TAILORING:
            pw_check, browser_check, context_check, page_check = await setup_and_login(email, l_email, l_pass, log_callback)
            # Close check browser completely to save resources during tailoring
            try:
                await safe_close(browser_check)
                await pw_check.stop()
            except:
                pass

        # Phase 2: Launch Producer (tailoring task) in background
        producer_task = asyncio.create_task(tailor_producer())

        # Wait until the producer pushes the first batch before launching the browser
        # This eliminates the idle time where the browser sits open waiting for Gemini
        while jobs_queue.empty() and not producer_task.done():
            await asyncio.sleep(1)

        # Once tailoring completes/starts producing batches, we relaunch Playwright for application
        pw_instance, browser_instance, context_instance, page_instance = await setup_and_login(email, l_email, l_pass, log_callback)

        try:
            # Phase 3: Consumer (Playwright Application Loop)
            await main(
                jobs_queue=jobs_queue,
                user_id=l_email,
                password=l_pass,
                progress_user=email,
                resume_url=resume_url,
                log_callback=checkpoint_callback,
                total_jobs=total_jobs,
                jobs_applied_counter=[total_jobs - len(remaining)],
                user_profile=user_profile,
                pw=pw_instance,
                browser=browser_instance,
                context=context_instance,
                page=page_instance,
                max_applies=daily_remaining_quota,
            )
        finally:
            tailor_cancel_event.set()
            if not producer_task.done():
                producer_task.cancel()
                try:
                    await producer_task
                except asyncio.CancelledError:
                    pass
            # Cleanup main browser instance
            try:
                await safe_close(browser_instance)
                await pw_instance.stop()
            except:
                pass

        # Reconcile any remaining unaccounted jobs on normal completion
        reconcile_unaccounted("not processed")

        # Build final success metrics
        total_done = len(applied_so_far) + len(failed_so_far)
        result = {
            "applied": applied_so_far,
            "failed": failed_so_far,
            "total_jobs": total_jobs,
            "success_rate": round(len(applied_so_far) / total_done * 100, 2) if total_done > 0 else 0,
        }
        log_callback({"progress": 100, "status": "done", "message": f"Workflow Complete! Applied: {len(applied_so_far)}, Failed: {len(failed_so_far)}"})

        # Update DB to completed status
        supabase.table("workflow_sessions").update({
            "status": "completed",
            "output_data": result
        }).eq("id", job_id).execute()

    except Exception as run_error:
        log.error(f"❌ Autoplay Pipeline Failed: {run_error}")
        
        # Cleanup any dangling browser processes
        try:
            if browser_instance:
                await safe_close(browser_instance)
            if pw_instance:
                await pw_instance.stop()
        except:
            pass

        # Clear the LinkedIn session from PostgreSQL ONLY since it is invalid/expired (session lost or login failed)
        if any(x in str(run_error).lower() for x in ["session connection lost", "login failed", "credentials missing", "unauthorized"]):
            try:
                clear_linkedin_context(email)
                log.info(f"🧹 Successfully cleared invalid LinkedIn session for {email}")
            except Exception as clear_err:
                print(f"Failed to clear linkedin context: {clear_err}")
        else:
            log.info("⚠️ Error is not session-related. Keeping LinkedIn session context intact.")

        # Reconcile all remaining jobs as failed due to connection loss
        reconcile_unaccounted("LinkedIn signed out" if is_session_lost(run_error) else "connection lost")

        # Build final partial results
        total_done = len(applied_so_far) + len(failed_so_far)
        result = {
            "applied": applied_so_far,
            "failed": failed_so_far,
            "total_jobs": total_jobs,
            "success_rate": round(len(applied_so_far) / total_done * 100, 2) if total_done > 0 else 0,
        }
        if is_session_lost(run_error):
            log_callback({"progress": 100, "status": "failed", "reconnect_linkedin": True,
                          "error": RECONNECT_MESSAGE,
                          "message": f"{RECONNECT_MESSAGE} Applied: {len(applied_so_far)}, Not applied: {len(failed_so_far)}"})
        else:
            log_callback({"progress": 100, "status": "failed", "message": f"Pipeline Aborted! Connection Lost. Applied: {len(applied_so_far)}, Failed: {len(failed_so_far)}"})

        # Update DB to failed status with the partial data
        supabase.table("workflow_sessions").update({
            "status": "failed",
            "output_data": result
        }).eq("id", job_id).execute()

        # Re-raise error to bubble up
        raise run_error

async def safe_close(object, timeout=3.0):
    if not object:
        return
    try:
        await asyncio.wait_for(object.close(), timeout=timeout)
    except asyncio.TimeoutError:
        print("⚠️ Timeout while closing Playwright object. Forcefully bypassing.")
    except Exception as e:
        print(f"⚠️ Error while closing Playwright object: {e}")
