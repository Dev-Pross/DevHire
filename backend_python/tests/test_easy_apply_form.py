"""Runs the Easy Apply agent on a local copy of LinkedIn's page layout. No network, no real applications."""
import os
import sys
import time
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright

import agents.apply_agent as aa
from agents.easy_apply_form import same_school
from agents.joining_date import asks_joining_date, date_texts, joining_date, notice_days

PAGE = """<!doctype html><body><main>
<button aria-label="Easy Apply to Job" onclick="openForm()">Easy Apply</button><button>Next</button></main>
<div role="dialog" style="position:fixed;top:0;right:0;width:300px;height:40px">
  <input placeholder="Search" data-testid="typeahead-input" componentkey="SearchResults_SearchTyahInputRef"></div>
<div id="host"></div>
<script>
const KIND='%(kind)s', BROKEN=%(broken)s, SILENT=%(silent)s, JOIN='%(join)s';
window.sent=null; let step=0, data={}, file=null, picked='Old_Saved.pdf', school='%(school)s', root, box;
const F={
 0:()=>`<h3>Contact info</h3><label for=p>Phone*</label><input id=p type=tel required>`,
 1:()=>`<h3>Resume</h3><button id=up type=button>Upload resume</button>
   <div>${[file,'Old_Saved.pdf'].filter(Boolean).map(n=>`<div><label><input type=radio name=cv value="${n}" ${picked==n?'checked':''}>${n}</label></div>`).join('')}</div>`,
 2:()=>`<h3>Education</h3>`+(school?`<div><label for=s>School*</label><input id=s type=text required value="${school}"><button id=del type=button>Delete education</button></div>`:'<p>None</p>'),
 3:()=>`<h3>Additional questions</h3><label for=y>How many years of work experience do you have with Python?*</label><input id=y type=text required><p id=e></p>
   ${JOIN?`<label for=j>What is your earliest possible date of joining?*</label><input id=j type=${JOIN=='picker'?'date':'text'} placeholder="${JOIN=='hint'?'dd/mm/yyyy':''}" required><p id=je></p>`:''}
   <fieldset><legend>Are you legally authorized to work in India?*</legend><input type=radio id=a1 name=au value=Yes required><label for=a1>Yes</label><input type=radio id=a2 name=au value=No><label for=a2>No</label></fieldset>`,
 4:()=>`<h3>Review your application</h3>`};
function openForm(){
  if(KIND=='shadow'){root=document.getElementById('host').attachShadow({mode:'open'})} else root=document.body;
  box=document.createElement(KIND=='legacy'?'div':'dialog'); if(KIND=='legacy')box.className='artdeco-modal';
  box.setAttribute('aria-labelledby','dialog-header'); root.appendChild(box);
  setTimeout(()=>{draw(); if(box.showModal)box.showModal()},800)}
const q=s=>box.querySelector(s);
function draw(){
  box.innerHTML=`<h2 id=dialog-header>Apply to Acme</h2><progress max=4 value=${step}></progress><form onsubmit="return false">${F[step]()}</form>
   <footer><button id=go type=button>${step==4?'Submit application':step==3?'Review':'Next'}</button></footer>`;
  q('#go').onclick=next;
  if(q('#up'))q('#up').onclick=()=>{const i=document.createElement('input');i.type='file';i.onchange=()=>{file=i.files[0].name;draw()};i.click()};
  box.querySelectorAll('[name=cv]').forEach(r=>r.onchange=()=>picked=r.value);
  if(q('#del'))q('#del').onclick=()=>{school='';window.deleted=true;draw()}}
function next(){
  if(step==0){if(!q('#p').value)return; data.phone=q('#p').value}
  if(step==3){const v=q('#y').value;
    if(BROKEN||!/^\\d+$/.test(v)){q('#e').textContent='Enter a whole number larger than 0';return}
    if(JOIN){const d=q('#j').value, ok={picker:/^\\d{4}-\\d\\d-\\d\\d$/,hint:/^\\d\\d\\/\\d\\d\\/\\d{4}$/,strict:/^\\d\\d\\/\\d\\d\\/\\d{4}$/}[JOIN];
      if(!ok.test(d)){q('#je').textContent='Please enter a valid date';return} data.join=d}
    const r=q('[name=au]:checked'); if(!r)return; data.years=v; data.auth=r.value}
  if(step==4){ if(SILENT)return; window.sent={...data,resume:picked}; box.innerHTML='<h2>Application sent</h2>';return}
  step++; draw()}
</script></body>"""


class EasyApplyForm(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.browser = None
        for opts in ({}, {"channel": "chrome"}, {"channel": "msedge"}):
            try:
                self.browser = await self.pw.chromium.launch(**opts)
                break
            except Exception:
                continue
        if not self.browser:
            await self.pw.stop()
            self.skipTest("no browser available")
        self.page = await self.browser.new_page()
        self.saved_education, aa.MY_EDUCATION = aa.MY_EDUCATION, [{"school": "Anna University"}]

    async def asyncTearDown(self):
        aa.MY_EDUCATION = self.saved_education
        await self.browser.close()
        await self.pw.stop()

    async def apply(self, kind="dialog", broken=False, silent=False, school="Anna University", join=""):
        js = {True: "true", False: "false"}
        await self.page.close()
        self.page = await self.browser.new_page()
        await self.page.set_content(PAGE % {"kind": kind, "broken": js[broken], "silent": js[silent], "school": school, "join": join})
        agent = aa.EasyApplyAgent(self.page, user_profile={"cached_answers": {
            "text::Search": "Wrong", "text::How many years of work experience do you have with Python?*": "2"}})
        agent.reset_for_new_job()
        t = time.time()
        self.assertTrue(await agent.find_and_click_easy_apply())
        ok = await agent.fill_and_submit_modal(
            {"first": "A", "last": "B", "email": "a@example.com", "phone": "9000000000"},
            {"name": "RESUME.pdf", "mimeType": "application/pdf", "buffer": b"%PDF-1.4"})
        self.seconds = time.time() - t
        return ok, agent, await self.page.evaluate("window.sent")

    async def check_sent(self, kind):
        ok, agent, sent = await self.apply(kind)
        self.assertTrue(ok)
        self.assertEqual(sent["resume"], "RESUME.pdf")      # not LinkedIn's saved one
        self.assertEqual(sent["phone"], "9000000000")
        self.assertEqual(sent["auth"], "Yes")
        self.assertTrue(sent["years"].isdigit())
        self.assertIsNone(await self.page.evaluate("window.deleted || null"))   # own school kept
        self.assertEqual(await self.page.locator("[data-testid=typeahead-input]").input_value(), "")
        self.assertLess(self.seconds, 90)

    async def test_native_dialog(self):
        await self.check_sent("dialog")

    async def test_form_in_shadow_root(self):
        await self.check_sent("shadow")

    async def test_older_modal(self):
        await self.check_sent("legacy")

    async def test_joining_date(self):
        day = date.today() + timedelta(days=7)
        for join, expected in (("picker", "%Y-%m-%d"), ("hint", "%d/%m/%Y"), ("strict", "%m/%d/%Y")):
            with self.subTest(join):
                ok, _, sent = await self.apply(join=join)
                self.assertTrue(ok)
                self.assertEqual(sent["join"], day.strftime(expected))

    async def test_rejected_field_stops_early_and_is_named(self):
        ok, agent, sent = await self.apply(broken=True)
        self.assertFalse(ok)
        self.assertIsNone(sent)
        self.assertIn("Python", agent.failure_reason)
        self.assertLess(self.seconds, 120)

    async def test_unconfirmed_submit_is_not_counted(self):
        ok, agent, _ = await self.apply(silent=True)
        self.assertFalse(ok)
        self.assertIn("did not confirm", agent.failure_reason)

    async def test_signed_out_session_stops_the_run(self):
        await self.page.set_content("<body>feed</body>")
        with self.assertRaises(Exception) as caught:      # no li_at cookie: LinkedIn shows the signed-out page
            await aa.safe_goto(self.page, "about:blank")
        self.assertTrue(aa.is_session_lost(caught.exception))
        await self.page.context.add_cookies([{"name": "li_at", "value": "x", "domain": ".linkedin.com", "path": "/"}])
        self.assertTrue(await aa.safe_goto(self.page, "about:blank"))

    async def test_wrong_school_is_removed(self):
        ok, _, sent = await self.apply(school="Harvard University")
        self.assertTrue(ok)
        self.assertTrue(await self.page.evaluate("window.deleted"))


class JoiningDate(unittest.TestCase):
    TODAY = date(2026, 12, 15)

    def day(self, **availability):
        return joining_date(availability, today=self.TODAY).isoformat()

    def test_which_date(self):
        self.assertEqual(self.day(), "2026-12-22")                                                        # nothing given
        self.assertEqual(self.day(notice_period="Immediate", earliest_start_date=""), "2026-12-22")
        self.assertEqual(self.day(notice_period="Immediate", earliest_start_date="2026-12-18"), "2026-12-18")  # their own date
        self.assertEqual(self.day(notice_period="Immediate", earliest_start_date="2026-11-01"), "2026-12-22")  # already past
        self.assertEqual(self.day(notice_period="30 days"), "2027-01-14")

    def test_notice_period_as_the_profile_saves_it(self):
        for value, days in (("Immediate", 0), ("15 days", 15), ("30_days", 30), ("2 months", 60), (90, 90),
                            ("15-30 days", 30), ("1.5 months", 45), ("two months", 60)):
            self.assertEqual(notice_days({"notice_period": value}), days)

    def test_which_questions(self):
        for q in ("Earliest possible date of joining", "What is your earliest joining date?*", "When can you join?",
                  "Expected start date", "Date you can start"):
            self.assertTrue(asks_joining_date(q), q)
        for q in ("Date of birth", "When did you start your last job?", "How many days do you need to join?", "Graduation date",
                  "Can you join by the start date?", "Notice period in days", "Why do you want to join us?",
                  "Start date of your internship", "Joining date at current organization", "When are you available for an interview?"):
            self.assertFalse(asks_joining_date(q), q)

    def test_answers(self):
        agent = object.__new__(aa.EasyApplyAgent)
        agent.app_prefs = {"availability": {"notice_period": "30 days", "notice_period_days": 30}}
        self.assertEqual(agent._get_availability_answer("What is your notice period?"), "30 days")
        self.assertEqual(agent._get_availability_answer("Notice period in days", "number"), "30")
        self.assertEqual(agent._get_availability_answer("Are you an immediate joiner?", "radio"), "No")
        self.assertEqual(agent._get_availability_answer("Are you serving your notice period?", "radio"), "No")

    def test_not_about_availability(self):
        agent = object.__new__(aa.EasyApplyAgent)
        agent.app_prefs = {"availability": {"notice_period": "120 days"}}
        for q in ("Is a laptop available with you?", "Do you have immediate family working here?", "How long have you worked with Python?",
                  "Years of experience with high availability systems", "Start date of your internship", "Are you available to work weekends?"):
            self.assertIsNone(agent._get_availability_answer(q), q)
        for q in ("Availability", "How soon can you join?", "How long will it take you to join?"):
            self.assertEqual(agent._get_availability_answer(q), "120 days", q)

    def test_formats(self):
        day = date(2026, 12, 22)
        self.assertEqual(date_texts(day, "date"), ["2026-12-22"])
        self.assertEqual(date_texts(day, "text", "mm/dd/yyyy")[0], "12/22/2026")
        self.assertEqual(date_texts(day, "text", "DD-MM-YYYY")[0], "22-12-2026")
        self.assertEqual(date_texts(day, "text", "dd/mm/yy")[0], "22/12/26")
        self.assertEqual(date_texts(day, "text", "DD-MMM-YYYY")[0], "22-Dec-2026")
        self.assertEqual(date_texts(day)[0], "22 Dec 2026")


class Schools(unittest.TestCase):
    def test_same_school(self):
        edu = [{"school": "Delhi University"}]
        self.assertTrue(same_school("delhi university", edu, strict=True))
        self.assertFalse(same_school("Delhi Technological University", edu, strict=True))
        self.assertFalse(same_school("Harvard University", edu))
        self.assertTrue(same_school("Any College", []))           # nothing to judge by
        self.assertFalse(same_school("Any College", [], strict=True))
        self.assertTrue(same_school("MVGR College of Engineering(A)", [{"school": "MVGR College of Engineering, Vizianagaram"}]))
        self.assertTrue(same_school("Indian Institute of Technology Bombay", [{"school": "IITB"}]))


if __name__ == "__main__":
    unittest.main()
